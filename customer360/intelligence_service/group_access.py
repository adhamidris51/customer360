"""Approved report destinations share the existing principal/scope authorization."""

from __future__ import annotations

import hashlib
from typing import Literal

from pydantic import Field, model_validator

from .access import READ_PERMISSIONS
from .database import _audit, _require_permission, _upsert_principal
from .models import PrincipalUpsert, StrictModel

AUTOMATIONS_MANAGE = "automations.manage"
AUTOMATIONS_SCHEDULE = "automations.schedule"
AUTOMATION_PERMISSIONS = (AUTOMATIONS_MANAGE, AUTOMATIONS_SCHEDULE)


class GroupUpdate(StrictModel):
    conversation_id: str = Field(min_length=1, max_length=255)
    display_name: str = Field(min_length=1, max_length=255)
    scope: Literal["all", "teams"]
    team_names: list[str] = Field(default_factory=list, max_length=100)
    active: bool = True
    chat_enabled: bool | None = None
    expected_revision: int = Field(ge=0)

    @model_validator(mode="after")
    def check_scope(self):
        if self.scope == "teams" and not self.team_names:
            raise ValueError("Select at least one team.")
        if self.scope == "all" and self.team_names:
            raise ValueError("All-customer scope cannot also select teams.")
        if len(set(self.team_names)) != len(self.team_names):
            raise ValueError("Duplicate team names.")
        return self


class AutomationPermissionUpdate(StrictModel):
    enabled: bool
    permission: Literal["automations.manage", "automations.schedule"] = "automations.manage"


class GroupAccessStore:
    def __init__(self, database):
        self.db = database

    def list_groups(self, actor: str, corp_id: str):
        with self.db.connection() as c:
            self._require_editor(c, actor)
            rows = c.execute(
                """SELECT g.*,p.active,p.chat_enabled FROM approved_groups g
                JOIN principals p ON p.principal_id=g.principal_id
                WHERE g.corp_id=%s ORDER BY g.display_name""",
                (corp_id,),
            ).fetchall()
            for row in rows:
                row["scopes"] = c.execute(
                    """SELECT scope_kind AS kind,scope_value AS value
                    FROM principal_scopes WHERE principal_id=%s""",
                    (row["principal_id"],),
                ).fetchall()
        return rows

    def save_group(self, actor: str, corp_id: str, value: GroupUpdate):
        principal = (
            "group:"
            + hashlib.sha256(
                (corp_id + "\0" + value.conversation_id).encode()
            ).hexdigest()
        )
        with self.db.connection() as c:
            _require_permission(c, actor, "access.manage")
            # Lock a stable principal row even when registering a new group.
            c.execute(
                "SELECT principal_id FROM principals WHERE principal_id=%s FOR UPDATE",
                (actor,),
            ).fetchone()
            previous = c.execute(
                """SELECT revision FROM approved_groups
                WHERE corp_id=%s AND conversation_id=%s FOR UPDATE""",
                (corp_id, value.conversation_id),
            ).fetchone()
            revision = int(previous["revision"]) if previous else 0
            if revision != value.expected_revision:
                raise ValueError("This group changed. Refresh before saving.")
            if value.team_names:
                known = {
                    r["team"]
                    for r in c.execute("""SELECT primary_owner_team AS team FROM customers
                    WHERE primary_owner_team IS NOT NULL UNION SELECT secondary_owner_team AS team
                    FROM customers WHERE secondary_owner_team IS NOT NULL""").fetchall()
                }
                if set(value.team_names) - known:
                    raise ValueError("Unknown team scope.")
            scopes = (
                [{"kind": "all", "value": ""}]
                if value.scope == "all"
                else [{"kind": "team", "value": name} for name in value.team_names]
            )
            _upsert_principal(
                c,
                PrincipalUpsert(
                    principal_id=principal,
                    display_name=value.display_name,
                    role="other",
                    permissions=sorted(READ_PERMISSIONS),
                    scopes=scopes,
                    active=value.active,
                ),
            )
            if value.chat_enabled is not None:
                c.execute("UPDATE principals SET chat_enabled=%s WHERE principal_id=%s",
                          (value.chat_enabled, principal))
            c.execute(
                """INSERT INTO approved_groups
                (corp_id,conversation_id,display_name,principal_id,revision)
                VALUES (%s,%s,%s,%s,%s) ON DUPLICATE KEY UPDATE display_name=VALUES(display_name),
                revision=VALUES(revision),updated_at=now()""",
                (
                    corp_id,
                    value.conversation_id,
                    value.display_name,
                    principal,
                    revision + 1,
                ),
            )
            c.execute(
                "UPDATE retrieval_sessions SET revoked_at=now() WHERE principal_id=%s AND revoked_at IS NULL",
                (principal,),
            )
            _audit(
                c,
                actor_principal_id=actor,
                target_principal_id=principal,
                event_type="group_access_updated",
                details=value.model_dump(),
            )
        return {"principal_id": principal, "revision": revision + 1}

    def resolve(self, corp_id: str, conversation_id: str):
        with self.db.connection() as c:
            row = c.execute(
                "SELECT g.principal_id,p.chat_enabled FROM approved_groups g JOIN principals p "
                "ON p.principal_id=g.principal_id WHERE g.corp_id=%s AND g.conversation_id=%s",
                (corp_id, conversation_id),
            ).fetchone()
        if row is None:
            raise PermissionError("This group is not approved for Customer360.")
        if not row["chat_enabled"]:
            raise PermissionError("group_reports_only: This group receives reports only; interactive questions are disabled.")
        return self.db.issue_session(
            row["principal_id"], self.db.settings.session_ttl_seconds
        )

    def permission_people(self, actor: str, corp_id: str):
        with self.db.connection() as c:
            _require_permission(c, actor, "access.manage")
            return c.execute(
                """SELECT p.principal_id,p.display_name,p.role,p.active,
                EXISTS(SELECT 1 FROM principal_permissions pp WHERE pp.principal_id=p.principal_id
                    AND pp.permission=%s) AS automations_enabled,
                EXISTS(SELECT 1 FROM principal_permissions pp WHERE pp.principal_id=p.principal_id
                    AND pp.permission=%s) AS scheduling_enabled FROM principals p
                JOIN dingtalk_identities d ON d.principal_id=p.principal_id
                WHERE d.corp_id=%s ORDER BY p.display_name""",
                (AUTOMATIONS_MANAGE, AUTOMATIONS_SCHEDULE, corp_id),
            ).fetchall()

    def set_permission(self, actor: str, corp_id: str, principal: str, enabled: bool,
                       permission: str = AUTOMATIONS_MANAGE):
        if permission not in AUTOMATION_PERMISSIONS:
            raise ValueError("Unknown automation permission.")
        with self.db.connection() as c:
            _require_permission(c, actor, "access.manage")
            if (
                c.execute(
                    "SELECT 1 FROM dingtalk_identities WHERE corp_id=%s AND principal_id=%s",
                    (corp_id, principal),
                ).fetchone()
                is None
            ):
                raise ValueError("Employee not found in this organization.")
            if enabled:
                c.execute(
                    "INSERT IGNORE INTO principal_permissions (principal_id,permission) VALUES (%s,%s)",
                    (principal, permission),
                )
            else:
                c.execute(
                    "DELETE FROM principal_permissions WHERE principal_id=%s AND permission=%s",
                    (principal, permission),
                )
            _audit(
                c,
                actor_principal_id=actor,
                target_principal_id=principal,
                event_type="automation_permission_updated",
                details={"enabled": enabled, "permission": permission},
            )
        return {"enabled": enabled, "permission": permission}

    @staticmethod
    def _require_editor(c, actor):
        try:
            _require_permission(c, actor, "access.manage")
        except PermissionError:
            _require_permission(c, actor, AUTOMATIONS_MANAGE)

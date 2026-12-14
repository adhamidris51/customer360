from __future__ import annotations

import difflib
import hashlib
import hmac
import json
import secrets
import string
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from importlib.resources import files
from typing import Mapping, Sequence
from zoneinfo import ZoneInfo

from mysql.connector import IntegrityError

from .access import (
    ACCESS_MANAGE_PERMISSION,
    ROLE_PRESETS,
    VALID_ROLES,
    AccessGrant,
    default_permissions,
)
from .catalog import FieldSpec
from .config import IntelligenceServiceSettings
from .db import MysqlPool, execute_script, mysql_connection
from .models import (
    AccessRequestDecision,
    AccessRequestCreate,
    AccessResolveRequest,
    BotUsageMessageCreate,
    BotUsageRuntimeUpdate,
    BotRuntimeEvents,
    BotUsageTurnComplete,
    BotUsageTurnStart,
    DirectAccessGrant,
    DirectAccessSubject,
    MemoryGetRequest,
    MemoryPutRequest,
    NotificationDelivery,
    PrincipalStatusUpdate,
    PrincipalUpsert,
    RuntimeAssetPublish,
    RuntimeAssetRevisionCreate,
)
from .query import QueryCompiler, QueryPage, page_from_rows
from .transcripts import serving_transcript


@dataclass(frozen=True)
class IssuedSession:
    token: str
    principal_id: str
    expires_at: datetime


class IntelligenceDatabase:
    def __init__(self, settings: IntelligenceServiceSettings) -> None:
        self.settings = settings
        import os
        if os.environ.get("CUSTOMER360_ARCHIVE_RESPONSES") == "1":
            from .archive import EvidenceStore
        else:
            from .evidence import EvidenceStore
        self.evidence = EvidenceStore(settings.evidence_directory) if settings.evidence_directory else None
        self.pool = MysqlPool(
            settings.database_url,
            max_size=settings.pool_max_size,
            name="customer360-intelligence",
        )

    def open(self) -> None:
        self.pool.open(wait=True, timeout=30)

    def close(self) -> None:
        self.pool.close()

    @contextmanager
    def connection(self):
        with self.pool.connection() as connection:
            yield connection

    def check(self) -> None:
        with self.connection() as connection:
            connection.execute("SELECT 1").fetchone()

    def migrate(self) -> list[int]:
        return apply_migrations(self.settings.database_url)

    def catalog(self) -> dict[str, dict[str, FieldSpec]]:
        with self.connection() as connection:
            rows = connection.execute(
                """
                SELECT entity_type,field_key,label,value_type,description,
                       filterable,sortable,aggregatable
                FROM dimension_definitions
                WHERE active=TRUE
                ORDER BY entity_type,field_key
                """
            ).fetchall()
        result: dict[str, dict[str, FieldSpec]] = {
            "customers": {}, "calls": {}, "events": {}
        }
        for row in rows:
            entity = str(row["entity_type"])
            result.setdefault(entity, {})[str(row["field_key"])] = FieldSpec(
                key=str(row["field_key"]),
                value_type=str(row["value_type"]),
                filterable=bool(row["filterable"]),
                sortable=bool(row["sortable"]),
                aggregatable=bool(row["aggregatable"]),
                label=str(row["label"]),
                description=str(row["description"] or ""),
            )
        return result

    def compiler(self) -> QueryCompiler:
        return QueryCompiler(
            self.catalog(),
            default_page_size=self.settings.query_default_page_size,
            max_page_size=self.settings.query_max_page_size,
        )

    def execute_query(self, request, access: AccessGrant) -> QueryPage:
        compiler = self.compiler()
        with self.connection() as connection:
            compiled = compiler.compile(request, access)
            rows = connection.execute(compiled.statement, compiled.parameters).fetchall(json_columns=compiled.json_fields)
        return page_from_rows(request, compiled, rows)

    def upsert_principal(self, value: PrincipalUpsert) -> None:
        with self.connection() as connection:
            _upsert_principal(connection, value)

    def principal_access(self, principal):
        with self.connection() as c:
            row=c.execute('''SELECT role FROM principals WHERE principal_id=%s AND active=TRUE
                AND (access_expires_at IS NULL OR access_expires_at>now())''',(principal,)).fetchone()
            if not row:
                raise PermissionError('Access is inactive or expired.')
            permissions=c.execute('SELECT permission FROM principal_permissions WHERE principal_id=%s',(principal,)).fetchall()
            scopes=c.execute('SELECT scope_kind,scope_value FROM principal_scopes WHERE principal_id=%s',(principal,)).fetchall()
        return AccessGrant(principal,row['role'],frozenset(r['permission'] for r in permissions),
            any(r['scope_kind']=='all' for r in scopes),
            tuple(r['scope_value'] for r in scopes if r['scope_kind']=='agent'),
            tuple(r['scope_value'] for r in scopes if r['scope_kind']=='team'))

    def issue_session(self, principal_id: str, ttl_seconds: int) -> IssuedSession:
        with self.connection() as connection:
            return _issue_session(connection, principal_id, ttl_seconds)

    def resolve_dingtalk_access(
        self, value: AccessResolveRequest, ttl_seconds: int
    ) -> dict[str, object]:
        corp_id = _required_text(value.corp_id, "corp_id")
        staff_id = _required_text(value.staff_id, "staff_id")
        with self.connection() as connection:
            row = connection.execute(
                """
                SELECT identity.principal_id,identity.crm_username,
                       principal.display_name,principal.role,principal.active,
                       principal.access_expires_at,principal.chat_enabled
                FROM dingtalk_identities identity
                JOIN principals principal
                  ON principal.principal_id=identity.principal_id
                WHERE identity.corp_id=%s AND identity.staff_id=%s
                """,
                (corp_id, staff_id),
            ).fetchone()
            if row is None:
                pending = connection.execute(
                    """
                    SELECT request_id FROM access_requests
                    WHERE corp_id=%s AND staff_id=%s AND status='pending'
                    """,
                    (corp_id, staff_id),
                ).fetchone()
                return {
                    "status": "pending" if pending else "unregistered",
                    "request_id": str(pending["request_id"]) if pending else None,
                }
            if not bool(row["active"]):
                return {"status": "suspended", "chat_enabled": bool(row["chat_enabled"])}
            expires_at = row["access_expires_at"]
            if expires_at is not None and expires_at <= datetime.now(timezone.utc):
                return {"status": "expired", "access_expires_at": expires_at, "chat_enabled": bool(row["chat_enabled"])}
            issued = _issue_session(
                connection, str(row["principal_id"]), ttl_seconds
            )
            return {
                "status": "active",
                "chat_enabled": bool(row["chat_enabled"]),
                "principal_id": str(row["principal_id"]),
                "display_name": row["display_name"],
                "role": str(row["role"]),
                "crm_username": row["crm_username"],
                "access_expires_at": expires_at,
                "retrieval_token": issued.token,
                "retrieval_expires_at": issued.expires_at,
                "permissions": [p["permission"] for p in connection.execute(
                    "SELECT permission FROM principal_permissions WHERE principal_id=%s",
                    (row["principal_id"],)).fetchall()],
            }

    def validate_crm_handler(self, crm_username: str) -> dict[str, object]:
        submitted = _required_text(crm_username, "crm_username")
        with self.connection() as connection:
            canonical = _canonical_crm_username(connection, submitted)
            facts = _crm_ownership_facts(connection, canonical)
        return {"status": "found", "crm_username": canonical, **facts}

    def search_crm_handlers(
        self, query: str, *, limit: int = 30
    ) -> list[str]:
        needle = str(query or "").strip()
        if not 1 <= limit <= 100:
            raise ValueError("CRM Handler search limit must be between 1 and 100.")
        if len(needle) < 2:
            return []
        with self.connection() as connection:
            rows = connection.execute(
                """
                WITH handlers AS (
                    SELECT primary_owner AS crm_username FROM customers
                    WHERE primary_owner IS NOT NULL AND TRIM(primary_owner)<>''
                    UNION
                    SELECT secondary_owner AS crm_username FROM customers
                    WHERE secondary_owner IS NOT NULL AND TRIM(secondary_owner)<>''
                )
                SELECT crm_username
                FROM handlers
                WHERE position(lower(%s) in lower(crm_username)) > 0
                ORDER BY
                    CASE
                        WHEN lower(crm_username)=lower(%s) THEN 0
                        WHEN left(lower(crm_username), length(%s))=lower(%s) THEN 1
                        ELSE 2
                    END,
                    crm_username
                LIMIT %s
                """,
                (needle, needle, needle, needle, limit),
            ).fetchall()
        return [str(row["crm_username"]) for row in rows]

    def create_access_request(
        self, value: AccessRequestCreate
    ) -> dict[str, object]:
        corp_id = _required_text(value.corp_id, "corp_id")
        staff_id = _required_text(value.staff_id, "staff_id")
        requested_role = _required_text(value.requested_role, "requested_role")
        department = _required_text(value.department, "department")
        region = _optional_text(value.region)
        custom_role = _optional_text(value.custom_role)
        access_reason = _optional_text(value.access_reason)
        if requested_role == "other" and not custom_role:
            raise ValueError("Enter your role when selecting Other.")
        submitted_crm_username = _optional_text(value.crm_username)
        requires_handler = requested_role in {"agent", "team_leader"}
        if requires_handler and not submitted_crm_username:
            raise ValueError("CRM Handler is required for Agents and Team Leaders.")
        request_id = "access-" + secrets.token_hex(16)
        with self.connection() as connection:
            crm_username = (
                _canonical_crm_username(connection, submitted_crm_username)
                if submitted_crm_username else None
            )
            identity = connection.execute(
                """
                SELECT principal.active,principal.access_expires_at
                FROM dingtalk_identities identity
                JOIN principals principal
                  ON principal.principal_id=identity.principal_id
                WHERE identity.corp_id=%s AND identity.staff_id=%s
                """,
                (corp_id, staff_id),
            ).fetchone()
            if identity is not None and bool(identity["active"]):
                expires = identity["access_expires_at"]
                if expires is None or expires > datetime.now(timezone.utc):
                    return {"status": "already_active"}
            pending = connection.execute(
                """
                SELECT request_id,requested_at
                FROM access_requests
                WHERE corp_id=%s AND staff_id=%s AND status='pending'
                """,
                (corp_id, staff_id),
            ).fetchone()
            if pending is not None:
                connection.execute(
                    """
                    UPDATE access_requests
                    SET display_name=%s,crm_username=%s,requested_role=%s,
                        department=%s,region=%s,custom_role=%s,
                        access_reason=%s,updated_at=now()
                    WHERE request_id=%s
                    """,
                    (
                        _optional_text(value.display_name), crm_username,
                        requested_role, department, region, custom_role, access_reason,
                        str(pending["request_id"]),
                    ),
                )
                return {
                    "status": "pending",
                    "request_id": str(pending["request_id"]),
                    "requested_at": pending["requested_at"],
                    "updated": True,
                }
            connection.execute(
                """
                INSERT INTO access_requests (
                    request_id,corp_id,staff_id,display_name,crm_username,
                    requested_role,department,region,custom_role,access_reason
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """,
                (
                    request_id, corp_id, staff_id,
                    _optional_text(value.display_name), crm_username,
                    requested_role, department, region, custom_role, access_reason,
                ),
            )
        return {"status": "pending", "request_id": request_id}

    def list_access_requests(
        self, *, actor_principal_id: str, request_status: str = "pending"
    ) -> list[dict[str, object]]:
        if request_status not in {"pending", "approved", "rejected", "cancelled"}:
            raise ValueError("Unsupported access request status.")
        with self.connection() as connection:
            _require_access_manager(connection, actor_principal_id)
            rows = connection.execute(
                """
                SELECT request.request_id,request.corp_id,request.staff_id,
                       request.display_name,request.crm_username,request.status,
                       request.requested_role,request.department,request.region,
                       request.custom_role,request.access_reason,
                       request.requested_at,request.decided_at,request.decided_by,
                       request.decision_note,
                       (SELECT count(*) FROM customers customer
                        WHERE customer.primary_owner=request.crm_username) AS primary_owner,
                       (SELECT count(*) FROM customers customer
                        WHERE customer.secondary_owner=request.crm_username) AS secondary_owner
                FROM access_requests request
                WHERE request.status=%s
                ORDER BY request.requested_at,request.request_id
                """,
                (request_status,),
            ).fetchall()
        results = []
        with self.connection() as connection:
            for row in rows:
                item = dict(row)
                crm_username = _optional_text(item.get("crm_username"))
                facts = (
                    _crm_ownership_facts(connection, crm_username)
                    if crm_username else {}
                )
                item["primary_owner_teams"] = facts.get("primary_owner_teams", [])
                item["secondary_owner_teams"] = facts.get("secondary_owner_teams", [])
                item["ownership_found"] = bool(
                    int(item.get("primary_owner") or 0)
                    or int(item.get("secondary_owner") or 0)
                )
                results.append(item)
        return results

    def access_options(self, *, actor_principal_id: str) -> dict[str, object]:
        with self.connection() as connection:
            _require_access_manager(connection, actor_principal_id)
            rows = connection.execute(
                """
                SELECT team_name FROM (
                    SELECT DISTINCT primary_owner_team AS team_name FROM customers
                    WHERE primary_owner_team IS NOT NULL AND TRIM(primary_owner_team)<>''
                    UNION
                    SELECT DISTINCT secondary_owner_team AS team_name FROM customers
                    WHERE secondary_owner_team IS NOT NULL AND TRIM(secondary_owner_team)<>''
                ) teams
                ORDER BY team_name
                """
            ).fetchall()
        return {
            "roles": [dict(item) for item in ROLE_PRESETS],
            "teams": [str(row["team_name"]) for row in rows],
            "max_people_per_grant": 30,
        }

    def decide_access_request(
        self, request_id: str, value: AccessRequestDecision
    ) -> dict[str, object]:
        with self.connection() as connection:
            _require_access_manager(connection, value.actor_principal_id)
            request = connection.execute(
                "SELECT * FROM access_requests WHERE request_id=%s FOR UPDATE",
                (request_id,),
            ).fetchone()
            if request is None:
                raise KeyError("Access request not found.")
            if str(request["status"]) != "pending":
                raise ValueError("Access request has already been decided.")
            target_principal_id: str | None = None
            if value.decision == "approve":
                requested_role = str(request["requested_role"])
                approved_role = value.approved_role or requested_role
                crm_username = _optional_text(request["crm_username"])
                if value.scope_kind == "agent":
                    if not crm_username:
                        raise ValueError("Own Portfolio access requires a validated CRM Handler.")
                    scopes = [{"kind": "agent", "value": crm_username}]
                elif value.scope_kind == "team":
                    team_names = sorted({
                        _required_text(team, "team_name")
                        for team in value.team_names
                    })
                    if not team_names:
                        raise ValueError("Select at least one team for team-scoped access.")
                    scopes = [
                        {"kind": "team", "value": team} for team in team_names
                    ]
                elif value.scope_kind == "all":
                    scopes = [{"kind": "all", "value": ""}]
                else:
                    raise ValueError("Choose the access scope before approval.")
                subject = DirectAccessSubject(
                    corp_id=str(request["corp_id"]),
                    staff_id=str(request["staff_id"]),
                    display_name=request["display_name"],
                    crm_username=crm_username,
                    role=approved_role,
                    scopes=scopes,
                )
                target_principal_id = _grant_subject(
                    connection,
                    actor_principal_id=value.actor_principal_id,
                    subject=subject,
                    action_url=value.action_url,
                )
            else:
                notification = (
                    "access_rejected", "Customer360 access request",
                    "Your access request was not approved. Contact the Customer360 administrator if needed."
                )
            connection.execute(
                """
                UPDATE access_requests
                SET status=%s,decided_at=now(),decided_by=%s,
                    decision_note=%s,updated_at=now()
                WHERE request_id=%s
                """,
                (
                    "approved" if value.decision == "approve" else "rejected",
                    value.actor_principal_id,
                    _optional_text(value.note),
                    request_id,
                ),
            )
            if value.decision == "reject":
                _queue_notification(
                    connection,
                    corp_id=str(request["corp_id"]),
                    staff_id=str(request["staff_id"]),
                    event_type=notification[0],
                    title=notification[1],
                    message=notification[2],
                    action_url=None,
                )
            _audit(
                connection,
                actor_principal_id=value.actor_principal_id,
                target_principal_id=target_principal_id,
                event_type=(
                    "access_request_approved"
                    if value.decision == "approve"
                    else "access_request_rejected"
                ),
                details={
                    "request_id": request_id,
                    "note": value.note,
                    "approved_role": (
                        approved_role if value.decision == "approve" else None
                    ),
                    "approved_scopes": (
                        scopes if value.decision == "approve" else []
                    ),
                },
            )
        return {
            "status": "approved" if value.decision == "approve" else "rejected",
            "request_id": request_id,
            "principal_id": target_principal_id,
            "notification": "queued",
        }

    def grant_direct_access(self, value: DirectAccessGrant, *, create_only: bool = False) -> list[dict[str, object]]:
        results: list[dict[str, object]] = []
        with self.connection() as connection:
            _require_access_manager(connection, value.actor_principal_id)
            for subject in value.subjects:
                principal_id = _grant_subject(
                    connection,
                    actor_principal_id=value.actor_principal_id,
                    subject=subject,
                    action_url=value.action_url,
                    queue_notification=value.notify,
                    create_only=create_only,
                )
                results.append(
                    {
                        "principal_id": principal_id,
                        "corp_id": subject.corp_id,
                        "staff_id": subject.staff_id,
                        "role": subject.role,
                        "status": "active" if subject.active else "suspended",
                    }
                )
        return results

    def bootstrap_admin(
        self,
        *,
        corp_id: str,
        staff_id: str,
        display_name: str | None = None,
    ) -> str:
        corp_id = _required_text(corp_id, "corp_id")
        staff_id = _required_text(staff_id, "staff_id")
        principal_id = _dingtalk_principal_id(corp_id, staff_id)
        with self.connection() as connection:
            other = connection.execute(
                """
                SELECT principal_id FROM principals
                WHERE role='admin' AND active=TRUE AND principal_id<>%s
                LIMIT 1
                """,
                (principal_id,),
            ).fetchone()
            if other is not None:
                raise PermissionError(
                    "An active admin already exists; use the access-management API."
                )
            return _grant_subject(
                connection,
                actor_principal_id=principal_id,
                subject=DirectAccessSubject(
                    corp_id=corp_id,
                    staff_id=staff_id,
                    display_name=display_name,
                    role="admin",
                    scopes=[{"kind": "all", "value": ""}],
                ),
                action_url=None,
                queue_notification=False,
            )

    def update_principal_status(
        self, principal_id: str, value: PrincipalStatusUpdate
    ) -> dict[str, object]:
        with self.connection() as connection:
            _require_access_manager(connection, value.actor_principal_id)
            target = connection.execute(
                "SELECT principal_id FROM principals WHERE principal_id=%s FOR UPDATE",
                (principal_id,),
            ).fetchone()
            if target is None:
                raise KeyError("Principal not found.")
            connection.execute(
                """
                UPDATE principals
                SET active=%s,access_expires_at=%s,updated_at=now()
                WHERE principal_id=%s
                """,
                (value.active, value.access_expires_at, principal_id),
            )
            if not value.active:
                connection.execute(
                    """
                    UPDATE retrieval_sessions SET revoked_at=now()
                    WHERE principal_id=%s AND revoked_at IS NULL
                    """,
                    (principal_id,),
                )
            _audit(
                connection,
                actor_principal_id=value.actor_principal_id,
                target_principal_id=principal_id,
                event_type="principal_status_updated",
                details={
                    "active": value.active,
                    "access_expires_at": (
                        value.access_expires_at.isoformat()
                        if value.access_expires_at else None
                    ),
                    "note": value.note,
                },
            )
        return {
            "principal_id": principal_id,
            "status": "active" if value.active else "suspended",
            "access_expires_at": value.access_expires_at,
        }

    def update_employee_chat(self, *, actor_principal_id, corp_id, principal_id, chat_enabled):
        """Change only inbound chat access; keep report scope and delivery active."""
        with self.connection() as c:
            _require_access_manager(c, actor_principal_id)
            row = c.execute(
                "SELECT p.chat_enabled FROM principals p JOIN dingtalk_identities i "
                "ON i.principal_id=p.principal_id WHERE p.principal_id=%s AND i.corp_id=%s FOR UPDATE",
                (principal_id, corp_id),
            ).fetchone()
            if row is None:
                raise KeyError("Employee not found.")
            c.execute("UPDATE principals SET chat_enabled=%s,updated_at=now() WHERE principal_id=%s",
                      (chat_enabled, principal_id))
            # A queued welcome must describe the current mode, not invite disabled chat.
            c.execute("UPDATE access_notification_outbox n JOIN dingtalk_identities i "
                      "ON i.corp_id=n.corp_id AND i.staff_id=n.staff_id "
                      "SET n.event_type=%s WHERE i.principal_id=%s AND n.status='pending' "
                      "AND n.event_type IN ('access_ready','access_reports_ready')",
                      ('access_ready' if chat_enabled else 'access_reports_ready', principal_id))
            _audit(c, actor_principal_id=actor_principal_id, target_principal_id=principal_id,
                   event_type="employee_chat_access_updated",
                   details={"previous": bool(row["chat_enabled"]), "chat_enabled": chat_enabled})
        return {"principal_id": principal_id, "chat_enabled": chat_enabled}

    def update_employee_guidance(self, *, actor_principal_id, corp_id, principal_id, enabled):
        """Toggle shared guidance management without replacing other permissions."""
        with self.connection() as c:
            _require_access_manager(c, actor_principal_id)
            row = c.execute(
                "SELECT p.principal_id FROM principals p JOIN dingtalk_identities i "
                "ON i.principal_id=p.principal_id WHERE p.principal_id=%s AND i.corp_id=%s FOR UPDATE",
                (principal_id, corp_id),
            ).fetchone()
            if row is None:
                raise KeyError("Employee not found.")
            previous = bool(c.execute(
                "SELECT 1 FROM principal_permissions WHERE principal_id=%s AND permission='strategies.manage'",
                (principal_id,),
            ).fetchone())
            if enabled:
                c.execute("INSERT IGNORE INTO principal_permissions (principal_id,permission) VALUES (%s,'strategies.manage')",
                          (principal_id,))
            else:
                c.execute("DELETE FROM principal_permissions WHERE principal_id=%s AND permission='strategies.manage'",
                          (principal_id,))
            _audit(c, actor_principal_id=actor_principal_id, target_principal_id=principal_id,
                   event_type="employee_guidance_access_updated",
                   details={"previous": previous, "enabled": enabled})
        return {"principal_id": principal_id, "enabled": enabled}

    def list_principals(
        self, *, actor_principal_id: str, limit: int = 200
    ) -> list[dict[str, object]]:
        if not 1 <= limit <= 2_000:
            raise ValueError("Principal list limit must be between 1 and 2000.")
        with self.connection() as connection:
            _require_access_manager(connection, actor_principal_id)
            rows = connection.execute(
                """
                SELECT principal.principal_id,principal.display_name,principal.role,
                       principal.active,principal.access_expires_at,principal.chat_enabled,
                       identity.corp_id,identity.staff_id,identity.crm_username,
                       COALESCE((
                           SELECT JSON_ARRAYAGG(permission.permission)
                           FROM principal_permissions permission
                           WHERE permission.principal_id=principal.principal_id
                       ),JSON_ARRAY()) AS permissions,
                       COALESCE((
                           SELECT JSON_ARRAYAGG(JSON_OBJECT(
                               'kind',scope.scope_kind,'value',scope.scope_value
                           ))
                           FROM principal_scopes scope
                           WHERE scope.principal_id=principal.principal_id
                       ),JSON_ARRAY()) AS scopes
                FROM principals principal
                LEFT JOIN dingtalk_identities identity
                  ON identity.principal_id=principal.principal_id
                ORDER BY (principal.display_name IS NULL),principal.display_name,
                         principal.principal_id
                LIMIT %s
                """,
                (limit,),
            ).fetchall()
        return [dict(row) for row in rows]

    def list_access_notifications(
        self, *, min_notification_id: int = 1, limit: int = 100
    ) -> list[dict[str, object]]:
        if min_notification_id < 1:
            raise ValueError("Minimum notification ID must be positive.")
        if not 1 <= limit <= 500:
            raise ValueError("Notification limit must be between 1 and 500.")
        with self.connection() as connection:
            rows = connection.execute(
                """
                SELECT notification_id,corp_id,staff_id,event_type,title,message,
                       action_url,status,attempts,last_error,created_at
                FROM access_notification_outbox
                WHERE notification_id >= %s
                  AND (
                    status='pending'
                    OR (
                      status='failed'
                      AND updated_at <= DATE_SUB(
                        UTC_TIMESTAMP(6),
                        INTERVAL LEAST(3600, 30 * POWER(2, LEAST(attempts, 7))) SECOND
                      )
                    )
                  )
                ORDER BY created_at,notification_id
                LIMIT %s
                """,
                (min_notification_id, limit),
            ).fetchall()
        return [dict(row) for row in rows]

    def record_notification_delivery(
        self, notification_id: int, value: NotificationDelivery
    ) -> dict[str, object]:
        with self.connection() as connection:
            updated = connection.execute(
                """
                UPDATE access_notification_outbox
                SET status=%s,attempts=attempts+1,last_error=%s,
                    delivered_at=CASE WHEN %s THEN now() ELSE delivered_at END,
                    updated_at=now()
                WHERE notification_id=%s
                """,
                (
                    "delivered" if value.delivered else "failed",
                    None if value.delivered else _optional_text(value.error),
                    value.delivered,
                    notification_id,
                ),
            )
            if updated.rowcount == 0:
                raise KeyError("Notification not found.")
            row = connection.execute(
                "SELECT notification_id,status,attempts "
                "FROM access_notification_outbox WHERE notification_id=%s",
                (notification_id,),
            ).fetchone()
        return dict(row)

    def access_for_session(self, token: str) -> AccessGrant:
        token_hash = _token_hash(token)
        with self.connection() as connection:
            session = connection.execute(
                """
                SELECT session.principal_id,principal.role
                FROM retrieval_sessions session
                JOIN principals principal
                  ON principal.principal_id=session.principal_id
                WHERE session.token_hash=%s
                  AND session.revoked_at IS NULL
                  AND session.expires_at>now()
                  AND principal.active=TRUE
                  AND (
                      principal.access_expires_at IS NULL
                      OR principal.access_expires_at>now()
                  )
                """,
                (token_hash,),
            ).fetchone()
            if session is None:
                raise PermissionError("Retrieval session is invalid or expired.")
            principal_id = str(session["principal_id"])
            permissions = connection.execute(
                "SELECT permission FROM principal_permissions WHERE principal_id=%s",
                (principal_id,),
            ).fetchall()
            scopes = connection.execute(
                "SELECT scope_kind,scope_value FROM principal_scopes WHERE principal_id=%s",
                (principal_id,),
            ).fetchall()
            connection.execute(
                "UPDATE retrieval_sessions SET last_used_at=now() WHERE token_hash=%s",
                (token_hash,),
            )
        grant = AccessGrant(
            principal_id=principal_id,
            role=str(session["role"]),
            permissions=frozenset(str(item["permission"]) for item in permissions),
            all_access=any(str(item["scope_kind"]) == "all" for item in scopes),
            agent_names=tuple(
                str(item["scope_value"])
                for item in scopes if str(item["scope_kind"]) == "agent"
            ),
            team_names=tuple(
                str(item["scope_value"])
                for item in scopes if str(item["scope_kind"]) == "team"
            ),
        )
        from .automation_store import AutomationStore
        return AutomationStore(self).restrict_session(token_hash, grant)

    def customers_get(self, customer_ids, access, *, connection=None, **kwargs):
        access.require("customers.read")
        scope, values = _customer_access_clause(access, alias="c")
        placeholders = ",".join(["%s"] * len(customer_ids))
        with (nullcontext(connection) if connection is not None else self.connection()) as db:
            rows = db.execute(f"SELECT c.* FROM customers c WHERE c.record_id IN ({placeholders}) AND ({scope})",
                              (*customer_ids,*values)).fetchall()
            for row in rows:
                row["events"] = db.execute("SELECT * FROM customer_events WHERE record_id=%s ORDER BY occurred_sort_at,event_id", (row["record_id"],)).fetchall()
        found = {r["record_id"]:r for r in rows}
        return {"customers":[found[x] for x in customer_ids if x in found],
                "not_found_customer_ids":[x for x in customer_ids if x not in found]}

    def calls_get(
        self,
        call_ids: Sequence[str],
        include: Sequence[str],
        access: AccessGrant,
        *, connection=None,
    ) -> dict[str, object]:
        access.require("calls.read")
        requested = tuple(dict.fromkeys(str(value) for value in call_ids))
        placeholders = ",".join("%s" for _ in requested)
        with self.connection() if connection is None else nullcontext(connection) as connection:
            access_sql, access_parameters = _customer_access_clause(access, alias="customer")
            rows = connection.execute(
                "SELECT cl.call_id,cl.record_id,cl.occurred_at,cl.agent_id,"
                "cl.agent_name,cl.team_name,cl.department,cl.region,"
                "cl.duration_seconds,cl.answer_status,cl.transcript_version_id,"
                "cl.projection_version,"
                "cl.source_updated_at,cl.created_at,cl.updated_at,"
                "transcript.transcript_text,transcript.transcript_payload "
                "FROM calls cl "
                "JOIN customers customer ON customer.record_id=cl.record_id "
                "LEFT JOIN call_transcripts transcript ON transcript.call_id=cl.call_id "
                "AND transcript.transcript_version_id=cl.transcript_version_id "
                f"WHERE cl.call_id IN ({placeholders}) AND {access_sql}",
                (*requested, *access_parameters),
            ).fetchall()
            found_ids = {str(row["call_id"]) for row in rows}
            dimensions = []
            if found_ids:
                found_placeholders = ",".join("%s" for _ in found_ids)
                dimensions = connection.execute(
                    "SELECT entity_id,field_key,value_text,value_number,value_boolean,"
                    "value_date,value_timestamp,value_json,as_of_date,updated_at "
                    "FROM entity_dimensions WHERE entity_type='calls' "
                    f"AND entity_id IN ({found_placeholders}) "
                    "ORDER BY entity_id,field_key",
                    tuple(found_ids),
                ).fetchall()
        dimensions_by_call = _dimensions_by_entity(dimensions)
        by_id = {str(row["call_id"]): row for row in rows}
        results = []
        for call_id in requested:
            source = by_id.get(call_id)
            if source is None:
                continue
            row = _normalized_row(
                source,
                json_fields={"transcript_payload"},
            )
            transcript_text = row.pop("transcript_text", None)
            transcript_payload = row.pop("transcript_payload", None)
            item: dict[str, object] = {
                "call_id": call_id,
                "metadata": row,
                "dimensions": dimensions_by_call.get(call_id, {}),
                "transcript_status": (
                    "available" if transcript_text or transcript_payload else "not_available"
                ),
            }
            if "transcript" in include:
                item["transcript"] = serving_transcript(
                    row.get("transcript_version_id"), transcript_text, transcript_payload
                )
            results.append(item)
        return {
            "schema_version": "2.0",
            "requested_call_ids": list(requested),
            "include": list(include),
            "calls": results,
            "not_found_call_ids": [
                call_id for call_id in requested if call_id not in found_ids
            ],
        }

    def memory_get(
        self, value: MemoryGetRequest, access: AccessGrant
    ) -> dict[str, object]:
        access.require("memory.read")
        with self.connection() as connection:
            if value.paths:
                placeholders = ",".join("%s" for _ in value.paths)
                rows = connection.execute(
                    "SELECT document_path,content,content_hash,revision,created_at,updated_at "
                    "FROM principal_memory_documents "
                    f"WHERE principal_id=%s AND document_path IN ({placeholders})",
                    (access.principal_id, *value.paths),
                ).fetchall()
            else:
                rows = connection.execute(
                    "SELECT document_path,content_hash,revision,created_at,updated_at "
                    "FROM principal_memory_documents WHERE principal_id=%s "
                    "ORDER BY document_path",
                    (access.principal_id,),
                ).fetchall()
        if not value.paths:
            return {
                "schema_version": "1.0",
                "mode": "list",
                "documents": [dict(row) for row in rows],
            }
        by_path = {str(row["document_path"]): dict(row) for row in rows}
        return {
            "schema_version": "1.0",
            "mode": "read",
            "requested_paths": value.paths,
            "documents": [by_path[path] for path in value.paths if path in by_path],
            "not_found_paths": [path for path in value.paths if path not in by_path],
        }

    def memory_put(
        self, value: MemoryPutRequest, access: AccessGrant
    ) -> dict[str, object]:
        access.require("memory.write")
        saved: list[dict[str, object]] = []
        with self.connection() as connection:
            for document in value.documents:
                content = document.content.replace("\r\n", "\n").replace("\r", "\n")
                content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
                current = connection.execute(
                    "SELECT revision FROM principal_memory_documents "
                    "WHERE principal_id=%s AND document_path=%s FOR UPDATE",
                    (access.principal_id, document.path),
                ).fetchone()
                if current is None:
                    if document.expected_revision is not None:
                        raise ValueError(
                            f"Memory document does not exist: {document.path}"
                        )
                    revision = 1
                    connection.execute(
                        "INSERT INTO principal_memory_documents "
                        "(principal_id,document_path,content,content_hash,revision) "
                        "VALUES (%s,%s,%s,%s,%s)",
                        (
                            access.principal_id,
                            document.path,
                            content,
                            content_hash,
                            revision,
                        ),
                    )
                else:
                    current_revision = int(current["revision"])
                    if document.expected_revision != current_revision:
                        raise ValueError(
                            "Memory document changed or was not read before updating: "
                            + document.path
                        )
                    revision = current_revision + 1
                    connection.execute(
                        "UPDATE principal_memory_documents "
                        "SET content=%s,content_hash=%s,revision=%s,updated_at=UTC_TIMESTAMP(6) "
                        "WHERE principal_id=%s AND document_path=%s",
                        (
                            content,
                            content_hash,
                            revision,
                            access.principal_id,
                            document.path,
                        ),
                    )
                saved.append(
                    {
                        "document_path": document.path,
                        "content_hash": content_hash,
                        "revision": revision,
                    }
                )
        return {"schema_version": "1.0", "documents": saved}

    def start_bot_usage_turn(self, value: BotUsageTurnStart) -> dict[str, object]:
        with self.connection() as connection:
            principal = connection.execute(
                "SELECT principal_id FROM principals WHERE principal_id=%s",
                (value.principal_id,),
            ).fetchone()
            if principal is None:
                raise KeyError("Principal not found.")
            scopes = connection.execute(
                """
                SELECT scope_kind,scope_value
                FROM principal_scopes
                WHERE principal_id=%s
                ORDER BY scope_kind,scope_value
                """,
                (value.principal_id,),
            ).fetchall()
            scope_snapshot = {
                "all_access": any(row["scope_kind"] == "all" for row in scopes),
                "agents": [
                    row["scope_value"] for row in scopes
                    if row["scope_kind"] == "agent"
                ],
                "teams": [
                    row["scope_value"] for row in scopes
                    if row["scope_kind"] == "team"
                ],
            }
            inserted = connection.execute(
                """
                INSERT IGNORE INTO bot_usage_turns (
                    audit_turn_id,principal_id,corp_id,staff_id,display_name,role,
                    conversation_type,conversation_id_hash,source_message_id_hash,
                    access_status,scope_snapshot,status
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,'accepted')
                """,
                (
                    value.audit_turn_id,
                    value.principal_id,
                    value.corp_id,
                    value.staff_id,
                    value.display_name,
                    value.role,
                    value.conversation_type,
                    _token_hash(value.conversation_id),
                    _token_hash(value.source_message_id),
                    value.access_status,
                    scope_snapshot,
                ),
            )
            if inserted.rowcount == 0:
                row = connection.execute(
                    """
                    SELECT audit_turn_id,status,received_at
                    FROM bot_usage_turns WHERE source_message_id_hash=%s
                    """,
                    (_token_hash(value.source_message_id),),
                ).fetchone()
                return dict(row)
            connection.execute(
                """
                INSERT INTO bot_usage_messages (
                    audit_turn_id,source_message_id_hash,sequence_no,message_text,is_steered
                ) VALUES (%s,%s,1,%s,FALSE)
                """,
                (
                    value.audit_turn_id,
                    _token_hash(value.source_message_id),
                    value.message_text,
                ),
            )
            row = connection.execute(
                "SELECT audit_turn_id,status,received_at FROM bot_usage_turns "
                "WHERE audit_turn_id=%s",
                (value.audit_turn_id,),
            ).fetchone()
        return dict(row)

    def append_bot_usage_message(
        self, audit_turn_id: str, value: BotUsageMessageCreate
    ) -> dict[str, object]:
        with self.connection() as connection:
            source_hash = _token_hash(value.source_message_id)
            existing = connection.execute(
                "SELECT message_id,sequence_no,created_at FROM bot_usage_messages "
                "WHERE source_message_id_hash=%s",
                (source_hash,),
            ).fetchone()
            if existing is not None:
                return dict(existing)
            turn = connection.execute(
                "SELECT audit_turn_id FROM bot_usage_turns WHERE audit_turn_id=%s",
                (audit_turn_id,),
            ).fetchone()
            if turn is None:
                raise KeyError("Usage turn not found.")
            sequence = connection.execute(
                "SELECT COALESCE(MAX(sequence_no),0)+1 AS sequence_no "
                "FROM bot_usage_messages WHERE audit_turn_id=%s",
                (audit_turn_id,),
            ).fetchone()
            connection.execute(
                """
                INSERT INTO bot_usage_messages (
                    audit_turn_id,source_message_id_hash,sequence_no,message_text,is_steered
                ) VALUES (%s,%s,%s,%s,%s)
                """,
                (
                    audit_turn_id,
                    source_hash,
                    int(sequence["sequence_no"]),
                    value.message_text,
                    value.is_steered,
                ),
            )
            row = connection.execute(
                "SELECT message_id,sequence_no,created_at FROM bot_usage_messages "
                "WHERE source_message_id_hash=%s",
                (source_hash,),
            ).fetchone()
        return dict(row)

    def update_bot_usage_runtime(
        self, audit_turn_id: str, value: BotUsageRuntimeUpdate
    ) -> dict[str, object]:
        with self.connection() as connection:
            updated = connection.execute(
                """
                UPDATE bot_usage_turns
                SET model=COALESCE(%s,model),
                    codex_thread_id=COALESCE(%s,codex_thread_id),
                    codex_turn_id=COALESCE(%s,codex_turn_id),
                    status='running',model_started_at=COALESCE(model_started_at,now())
                WHERE audit_turn_id=%s
                """,
                (
                    value.model,
                    value.codex_thread_id,
                    value.codex_turn_id,
                    audit_turn_id,
                ),
            )
            if updated.rowcount == 0:
                raise KeyError("Usage turn not found.")
            row = connection.execute(
                "SELECT audit_turn_id,status,model_started_at FROM bot_usage_turns "
                "WHERE audit_turn_id=%s",
                (audit_turn_id,),
            ).fetchone()
        return dict(row)

    def complete_bot_usage_turn(
        self, audit_turn_id: str, value: BotUsageTurnComplete
    ) -> dict[str, object]:
        with self.connection() as connection:
            updated = connection.execute(
                """
                UPDATE bot_usage_turns
                SET status=%s,response_title=%s,response_text=%s,error_code=%s,
                    error_text=%s,input_tokens=%s,cached_input_tokens=%s,
                    output_tokens=%s,reasoning_output_tokens=%s,total_tokens=%s,
                    first_response_ms=%s,total_latency_ms=%s,
                    first_response_at=CASE WHEN %s IS NULL THEN first_response_at
                        ELSE DATE_ADD(received_at, INTERVAL %s MICROSECOND) END,
                    completed_at=now()
                WHERE audit_turn_id=%s
                """,
                (
                    value.status,
                    value.response_title,
                    value.response_text,
                    value.error_code,
                    value.error_text,
                    value.input_tokens,
                    value.cached_input_tokens,
                    value.output_tokens,
                    value.reasoning_output_tokens,
                    value.total_tokens,
                    value.first_response_ms,
                    value.total_latency_ms,
                    value.first_response_ms,
                    (
                        value.first_response_ms * 1_000
                        if value.first_response_ms is not None else None
                    ),
                    audit_turn_id,
                ),
            )
            if updated.rowcount == 0:
                raise KeyError("Usage turn not found.")
            row = connection.execute(
                "SELECT audit_turn_id,status,completed_at FROM bot_usage_turns "
                "WHERE audit_turn_id=%s",
                (audit_turn_id,),
            ).fetchone()
        return dict(row)

    def record_bot_tool_call(
        self,
        *,
        tool_call_id: str,
        audit_turn_id: str | None,
        principal_id: str,
        tool_name: str,
        arguments: Mapping[str, object],
        succeeded: bool,
        rows_returned: int | None,
        response_bytes: int | None,
        response: object | None,
        has_more: bool,
        next_cursor: str | None,
        was_truncated: bool,
        duration_ms: int,
        error_code: str | None = None,
        error_text: str | None = None,
        started_at: datetime | None = None,
    ) -> None:
        from .evidence import NOT_RETAINED
        if not (isinstance(response,dict) and response.get("_customer360_evidence")==1):
            response = self.evidence.preserve(response) if self.evidence else dict(NOT_RETAINED)
        with self.connection() as connection:
            linked_turn = None
            if audit_turn_id:
                linked = connection.execute(
                    """
                    SELECT audit_turn_id FROM bot_usage_turns
                    WHERE audit_turn_id=%s AND principal_id=%s
                    """,
                    (audit_turn_id, principal_id),
                ).fetchone()
                linked_turn = str(linked["audit_turn_id"]) if linked else None
            sequence_no = None
            if linked_turn:
                sequence = connection.execute(
                    "SELECT COALESCE(MAX(sequence_no),0)+1 AS sequence_no "
                    "FROM bot_usage_tool_calls WHERE audit_turn_id=%s",
                    (linked_turn,),
                ).fetchone()
                sequence_no = int(sequence["sequence_no"])
            connection.execute(
                """
                INSERT IGNORE INTO bot_usage_tool_calls (
                    tool_call_id,audit_turn_id,principal_id,sequence_no,tool_name,
                    arguments,response_payload,status,rows_returned,response_bytes,
                    has_more,next_cursor,was_truncated,duration_ms,error_code,error_text,
                    started_at
                ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
                """,
                (
                    tool_call_id,
                    linked_turn,
                    principal_id,
                    sequence_no,
                    tool_name,
                    dict(arguments),
                    response,
                    "completed" if succeeded else "failed",
                    rows_returned,
                    response_bytes,
                    has_more,
                    next_cursor,
                    was_truncated,
                    max(0, duration_ms),
                    error_code,
                    error_text,
                    started_at or datetime.now(timezone.utc),
                ),
            )

    def list_runtime_assets(
        self, *, actor_principal_id: str
    ) -> list[dict[str, object]]:
        with self.connection() as connection:
            _require_permission(connection, actor_principal_id, "strategies.manage")
            rows = connection.execute(
                """
                SELECT asset.asset_id,asset.asset_type,asset.asset_path,
                       COALESCE(latest.display_name,asset.display_name) AS display_name,asset.enabled,asset.published_revision_id,
                       latest.revision_id AS latest_revision_id,
                       latest.revision_number AS latest_revision_number,
                       latest.content AS latest_content,
                       latest.content_hash AS latest_content_hash,
                       latest.created_by AS latest_created_by,
                       latest.created_at AS latest_created_at,
                       asset.created_at,asset.updated_at
                FROM runtime_assets asset
                LEFT JOIN runtime_asset_revisions latest
                  ON latest.asset_id=asset.asset_id
                 AND latest.revision_number=(
                     SELECT MAX(revision.revision_number)
                     FROM runtime_asset_revisions revision
                     WHERE revision.asset_id=asset.asset_id
                 )
                ORDER BY asset.asset_type,asset.asset_id
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def runtime_asset_history(self, asset_id: str, *, actor_principal_id: str) -> list[dict[str, object]]:
        """Content changes and publication actions, with verified audit actors."""
        with self.connection() as connection:
            _require_permission(connection, actor_principal_id, "strategies.manage")
            revisions = connection.execute(
                "SELECT r.*,COALESCE(p.display_name,r.created_by) AS actor "
                "FROM runtime_asset_revisions r LEFT JOIN principals p ON p.principal_id=r.created_by "
                "WHERE r.asset_id=%s ORDER BY r.revision_number", (asset_id,),
            ).fetchall()
            publications = connection.execute(
                "SELECT a.created_at,a.details,COALESCE(p.display_name,a.actor_principal_id) AS actor "
                "FROM access_audit_events a LEFT JOIN principals p ON p.principal_id=a.actor_principal_id "
                "WHERE a.event_type='runtime_asset_published' AND "
                "JSON_UNQUOTE(JSON_EXTRACT(a.details,'$.asset_id')) COLLATE utf8mb4_0900_bin=%s ORDER BY a.audit_id", (asset_id,),
            ).fetchall()
        changes, previous, previous_name = [], "", None
        for row in revisions:
            content = str(row["content"])
            name = row.get("display_name")
            metadata_diff = (["-Name: " + str(previous_name), "+Name: " + str(name)]
                             if previous_name is not None and name != previous_name else [])
            changes.append({"action": "Draft saved", "actor": row["actor"],
                            "created_at": row["created_at"], "revision_id": row["revision_id"],
                            "diff": metadata_diff + list(difflib.unified_diff(previous.splitlines(), content.splitlines(),
                                                             fromfile="Before", tofile="After", lineterm=""))})
            previous, previous_name = content, name
        revision_content = {row["revision_id"]: str(row["content"]) for row in revisions}
        for row in publications:
            details = row["details"]
            if isinstance(details, str):
                details = json.loads(details)
            changes.append({"action": "Published" if details.get("enabled") else "Disabled",
                            "actor": row["actor"], "created_at": row["created_at"],
                            "revision_id": details.get("revision_id"),
                            "diff": list(difflib.unified_diff(
                                revision_content.get(details.get("previous_revision_id"), "").splitlines(),
                                revision_content.get(details.get("revision_id"), "").splitlines(),
                                fromfile="Before publication", tofile="After publication", lineterm=""))
                            if details.get("enabled") else []})
        return sorted(changes, key=lambda item: str(item["created_at"]), reverse=True)

    def save_runtime_asset_revision(
        self,
        asset_id: str,
        value: RuntimeAssetRevisionCreate,
        *,
        actor_principal_id: str,
    ) -> dict[str, object]:
        normalized_id = _runtime_asset_id(asset_id)
        content = value.content.replace("\r\n", "\n").replace("\r", "\n")
        asset_path = (
            f"guidance/{normalized_id}.md"
            if value.asset_type == "instruction"
            else f"skills/{normalized_id}/SKILL.md"
        )
        revision_id = "assetrev-" + secrets.token_hex(16)
        content_hash = hashlib.sha256(content.encode("utf-8")).hexdigest()
        with self.connection() as connection:
            _require_permission(connection, actor_principal_id, "strategies.manage")
            existing = connection.execute(
                "SELECT asset_type FROM runtime_assets WHERE asset_id=%s FOR UPDATE",
                (normalized_id,),
            ).fetchone()
            if existing is not None and str(existing["asset_type"]) != value.asset_type:
                raise ValueError("An existing runtime asset cannot change type.")
            connection.execute(
                """
                INSERT INTO runtime_assets (
                    asset_id,asset_type,asset_path,display_name,enabled
                ) VALUES (%s,%s,%s,%s,TRUE)
                ON DUPLICATE KEY UPDATE
                    updated_at=UTC_TIMESTAMP(6)
                """,
                (normalized_id, value.asset_type, asset_path, value.display_name.strip()),
            )
            latest = connection.execute(
                "SELECT revision_id,revision_number FROM runtime_asset_revisions "
                "WHERE asset_id=%s ORDER BY revision_number DESC LIMIT 1",
                (normalized_id,),
            ).fetchone()
            if value.expected_revision_id is not None and value.expected_revision_id != (latest["revision_id"] if latest else ""):
                raise ValueError("This guidance was changed by another editor. Reload it before saving.")
            revision_number = int(latest["revision_number"] if latest else 0) + 1
            connection.execute(
                """
                INSERT INTO runtime_asset_revisions (
                    revision_id,asset_id,revision_number,content,content_hash,created_by,display_name
                ) VALUES (%s,%s,%s,%s,%s,%s,%s)
                """,
                (
                    revision_id, normalized_id, revision_number, content,
                    content_hash, actor_principal_id, value.display_name.strip(),
                ),
            )
        return {
            "asset_id": normalized_id,
            "asset_type": value.asset_type,
            "asset_path": asset_path,
            "revision_id": revision_id,
            "revision_number": revision_number,
            "content_hash": content_hash,
            "published": False,
        }

    def publish_runtime_asset(
        self,
        asset_id: str,
        value: RuntimeAssetPublish,
        *,
        actor_principal_id: str,
    ) -> dict[str, object]:
        normalized_id = _runtime_asset_id(asset_id)
        with self.connection() as connection:
            _require_permission(connection, actor_principal_id, "strategies.manage")
            previous = connection.execute(
                "SELECT published_revision_id FROM runtime_assets WHERE asset_id=%s FOR UPDATE",
                (normalized_id,),
            ).fetchone()
            revision = connection.execute(
                "SELECT revision_id,display_name FROM runtime_asset_revisions "
                "WHERE asset_id=%s AND revision_id=%s",
                (normalized_id, value.revision_id),
            ).fetchone()
            if revision is None:
                raise KeyError("Runtime asset revision not found.")
            connection.execute(
                "UPDATE runtime_assets SET published_revision_id=%s,enabled=%s,display_name=COALESCE(%s,display_name),"
                "updated_at=UTC_TIMESTAMP(6) WHERE asset_id=%s",
                (value.revision_id, value.enabled, revision["display_name"], normalized_id),
            )
            _audit(connection, actor_principal_id=actor_principal_id, target_principal_id=None,
                   event_type="runtime_asset_published", details={
                       "asset_id": normalized_id, "revision_id": value.revision_id, "enabled": value.enabled,
                       "previous_revision_id": previous["published_revision_id"] if previous else None})
        return {
            "asset_id": normalized_id,
            "published_revision_id": value.revision_id,
            "enabled": value.enabled,
        }

    def published_runtime_assets(self) -> list[dict[str, object]]:
        with self.connection() as connection:
            rows = connection.execute(
                """
                SELECT asset.asset_id,asset.asset_type,asset.asset_path,
                       asset.display_name,revision.revision_id,
                       revision.revision_number,revision.content,
                       revision.content_hash,asset.updated_at
                FROM runtime_assets asset
                JOIN runtime_asset_revisions revision
                  ON revision.revision_id=asset.published_revision_id
                 AND revision.asset_id=asset.asset_id
                WHERE asset.enabled=TRUE
                ORDER BY asset.asset_type,asset.asset_id
                """
            ).fetchall()
        return [dict(row) for row in rows]

    def bot_usage_overview(
        self, *, actor_principal_id: str, days: int = 7, period: str = "days"
    ) -> dict[str, object]:
        if not 1 <= days <= 365:
            raise ValueError("Usage range must be between 1 and 365 days.")
        if period not in {"days", "ytd", "all"}:
            raise ValueError("Usage period must be days, ytd or all.")
        end = datetime.now(timezone.utc)
        if period == "ytd":
            local = end.astimezone(ZoneInfo("UTC"))
            start = local.replace(month=1, day=1, hour=0, minute=0, second=0,
                                  microsecond=0).astimezone(timezone.utc)
        else:
            start = end - timedelta(days=days) if period == "days" else None
        # One captured window for every aggregate; no conversation content is loaded.
        bounds = (start.replace(tzinfo=None) if start else None,
                  start.replace(tzinfo=None) if start else None, end.replace(tzinfo=None))
        with self.connection() as connection:
            _require_access_manager(connection, actor_principal_id)
            summary = connection.execute(
                """
                SELECT count(*) AS requests,
                       count(DISTINCT principal_id) AS active_users,
                       SUM(CASE WHEN status='completed' THEN 1 ELSE 0 END) AS completed,
                       SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed,
                       ROUND(AVG(total_latency_ms)) AS avg_latency_ms,
                       ROUND(AVG(first_response_ms)) AS avg_first_response_ms,
                       COALESCE(sum(total_tokens),0) AS total_tokens,
                       COALESCE(sum((SELECT count(*) FROM bot_usage_messages m WHERE m.audit_turn_id=t.audit_turn_id)),0) AS messages
                FROM bot_usage_turns t
                WHERE (%s IS NULL OR received_at >= %s) AND received_at <= %s
                """,
                bounds,
            ).fetchone()
            users = connection.execute(
                """
                SELECT t.principal_id,COALESCE(max(t.display_name),t.principal_id) AS display_name,
                       max(t.role) AS role,count(*) AS requests,
                       SUM(CASE WHEN t.status='completed' THEN 1 ELSE 0 END) AS completed,
                       SUM(CASE WHEN t.status='failed' THEN 1 ELSE 0 END) AS failed,
                       ROUND(AVG(t.total_latency_ms)) AS avg_latency_ms,
                       COALESCE(sum(t.total_tokens),0) AS total_tokens,
                       max(t.received_at) AS last_used_at
                FROM bot_usage_turns t
                WHERE (%s IS NULL OR t.received_at >= %s) AND t.received_at <= %s
                GROUP BY t.principal_id
                ORDER BY requests DESC,last_used_at DESC
                LIMIT 50
                """,
                bounds,
            ).fetchall()
            tools = connection.execute(
                """
                SELECT tool_name,count(*) AS calls,
                       SUM(CASE WHEN status='failed' THEN 1 ELSE 0 END) AS failed,
                       ROUND(AVG(duration_ms)) AS avg_duration_ms,
                       COALESCE(sum(rows_returned),0) AS rows_returned
                FROM bot_usage_tool_calls
                WHERE (%s IS NULL OR started_at >= %s) AND started_at <= %s
                GROUP BY tool_name ORDER BY calls DESC
                """,
                bounds,
            ).fetchall()
        return {
            "days": days,
            "period": period,
            "start_at": start.isoformat() if start else None,
            "end_at": end.isoformat(),
            "summary": dict(summary),
            "users": [dict(row) for row in users],
            "tools": [dict(row) for row in tools],
        }

    def list_bot_usage_sessions(self, *, actor_principal_id: str, query: str = "",
                                turn_status: str = "", limit: int = 50,
                                offset: int = 0) -> list[dict[str, object]]:
        if not 1 <= limit <= 200 or not 0 <= offset <= 1_000_000:
            raise ValueError("Invalid usage pagination.")
        needle = query.strip()
        with self.connection() as connection:
            _require_access_manager(connection, actor_principal_id)
            rows = connection.execute(
                """WITH requests AS (
                  SELECT t.*,
                    COALESCE(NULLIF(codex_thread_id,''),audit_turn_id) AS session_key,
                    ROW_NUMBER() OVER (PARTITION BY principal_id,conversation_id_hash,
                      COALESCE(NULLIF(codex_thread_id,''),audit_turn_id)
                      ORDER BY received_at DESC,audit_turn_id DESC) AS position,
                    (SELECT message_text FROM bot_usage_messages m WHERE
                     m.audit_turn_id=t.audit_turn_id ORDER BY sequence_no LIMIT 1) AS request_text,
                    (SELECT COUNT(*) FROM bot_usage_tool_calls c WHERE
                     c.audit_turn_id=t.audit_turn_id) AS tool_count,
                    ((%s='' OR t.status=%s) AND (%s='' OR
                      LOWER(COALESCE(t.display_name,'')) LIKE LOWER(CONCAT('%%',%s,'%%')) OR
                      LOWER(t.staff_id) LIKE LOWER(CONCAT('%%',%s,'%%')) OR EXISTS (
                        SELECT 1 FROM bot_usage_messages m WHERE m.audit_turn_id=t.audit_turn_id
                        AND LOWER(m.message_text) LIKE LOWER(CONCAT('%%',%s,'%%'))))) AS matches_filter
                  FROM bot_usage_turns t
                ) SELECT MIN(audit_turn_id) AS audit_turn_id,MAX(display_name) AS display_name,
                  MAX(staff_id) AS staff_id,MAX(role) AS role,
                  MAX(conversation_type) AS conversation_type,MAX(codex_thread_id) AS codex_thread_id,
                  MIN(received_at) AS received_at,MAX(received_at) AS last_received_at,
                  COUNT(*) AS request_count,SUM(status='failed') AS failed_count,
                  SUM(status='running') AS running_count,SUM(tool_count) AS tool_call_count,
                  SUM(total_tokens) AS total_tokens,
                  MAX(CASE WHEN position=1 THEN request_text END) AS request_text
                FROM requests GROUP BY principal_id,conversation_id_hash,session_key
                HAVING MAX(matches_filter)=1
                ORDER BY last_received_at DESC,audit_turn_id LIMIT %s OFFSET %s""",
                (turn_status, turn_status, needle, needle, needle, needle, limit, offset),
            ).fetchall()
        return [dict(row) for row in rows]

    def bot_usage_session_detail(self, *, actor_principal_id: str,
                                 audit_turn_id: str, include_content: bool = True) -> dict[str, object]:
        with self.connection() as connection:
            _require_access_manager(connection, actor_principal_id)
            anchor = connection.execute(
                "SELECT codex_thread_id,principal_id,conversation_id_hash FROM bot_usage_turns "
                "WHERE audit_turn_id=%s", (audit_turn_id,),
            ).fetchone()
            if anchor is None:
                raise KeyError("Usage session not found.")
            if anchor.get("codex_thread_id"):
                clause = "codex_thread_id=%s AND principal_id=%s AND conversation_id_hash=%s"
                args = (anchor["codex_thread_id"], anchor["principal_id"], anchor["conversation_id_hash"])
            else:
                clause, args = "audit_turn_id=%s", (audit_turn_id,)
            response_fields = ("response_text,error_text" if include_content
                               else "NULL AS response_text,NULL AS error_text")
            message_fields = ("m.*" if include_content else
                              "m.audit_turn_id,m.sequence_no,LEFT(m.message_text,280) AS message_text,m.created_at")
            preview_filter = ("" if include_content else
                              "WHERE m.sequence_no=(SELECT MIN(first_message.sequence_no) "
                              "FROM bot_usage_messages first_message "
                              "WHERE first_message.audit_turn_id=m.audit_turn_id) ")
            turns = connection.execute(
                "SELECT audit_turn_id,display_name,staff_id,role,conversation_type,status,model,"
                "received_at,completed_at,first_response_ms,total_latency_ms,total_tokens,"
                "cached_input_tokens," + response_fields + " FROM bot_usage_turns WHERE "
                + clause + " ORDER BY received_at,audit_turn_id", args,
            ).fetchall()
            messages = connection.execute(
                "SELECT " + message_fields + " FROM bot_usage_messages m "
                "JOIN (SELECT audit_turn_id FROM "
                "bot_usage_turns WHERE " + clause + ") s ON s.audit_turn_id=m.audit_turn_id " +
                preview_filter +
                "ORDER BY m.created_at,m.sequence_no", args,
            ).fetchall()
        by_turn: dict[str, list] = {}
        for message in messages:
            by_turn.setdefault(message["audit_turn_id"], []).append(dict(message))
        return {"anchor_turn_id": audit_turn_id, "codex_thread_id": anchor.get("codex_thread_id"),
                "turns": [{**dict(turn), "messages": by_turn.get(turn["audit_turn_id"], [])}
                          for turn in turns]}

    def list_bot_usage_turns(
        self,
        *,
        actor_principal_id: str,
        query: str = "",
        turn_status: str = "",
        limit: int = 50,
        offset: int = 0,
    ) -> list[dict[str, object]]:
        if not 1 <= limit <= 200 or not 0 <= offset <= 1_000_000:
            raise ValueError("Invalid usage pagination.")
        needle = str(query or "").strip()
        with self.connection() as connection:
            _require_access_manager(connection, actor_principal_id)
            rows = connection.execute(
                """
                SELECT t.audit_turn_id,t.principal_id,t.display_name,t.staff_id,t.role,
                       t.conversation_type,t.status,t.model,t.received_at,t.completed_at,
                       t.first_response_ms,t.total_latency_ms,t.total_tokens,
                       t.response_title,
                       (SELECT message_text FROM bot_usage_messages m
                        WHERE m.audit_turn_id=t.audit_turn_id ORDER BY sequence_no LIMIT 1) AS request_text,
                       (SELECT count(*) FROM bot_usage_messages m
                        WHERE m.audit_turn_id=t.audit_turn_id) AS message_count,
                       (SELECT count(*) FROM bot_usage_tool_calls c
                        WHERE c.audit_turn_id=t.audit_turn_id) AS tool_call_count
                FROM bot_usage_turns t
                WHERE (%s='' OR t.status=%s)
                  AND (%s='' OR LOWER(COALESCE(t.display_name,'')) LIKE LOWER(CONCAT('%%',%s,'%%'))
                       OR LOWER(t.staff_id) LIKE LOWER(CONCAT('%%',%s,'%%'))
                       OR EXISTS (SELECT 1 FROM bot_usage_messages m
                                  WHERE m.audit_turn_id=t.audit_turn_id
                                    AND LOWER(m.message_text) LIKE LOWER(CONCAT('%%',%s,'%%'))))
                ORDER BY t.received_at DESC
                LIMIT %s OFFSET %s
                """,
                (
                    turn_status, turn_status, needle, needle, needle, needle,
                    limit, offset,
                ),
            ).fetchall()
        return [dict(row) for row in rows]

    def append_bot_runtime_events(self, audit_turn_id: str, value: BotRuntimeEvents) -> dict[str, object]:
        with self.connection() as connection:
            if not connection.execute(
                "SELECT audit_turn_id FROM bot_usage_turns WHERE audit_turn_id=%s", (audit_turn_id,)
            ).fetchone():
                raise KeyError("Usage turn not found.")
            for event in value.events:
                connection.execute(
                    """INSERT INTO bot_runtime_events
                    (event_id,audit_turn_id,sequence_no,kind,occurred_at,payload)
                    VALUES (%s,%s,%s,%s,%s,%s)
                    ON DUPLICATE KEY UPDATE event_id=event_id""",
                    (event.event_id, audit_turn_id, event.sequence_no, event.kind,
                     event.occurred_at, event.payload),
                )
        return {"accepted": len(value.events)}

    def bot_usage_turn_detail(
        self, *, actor_principal_id: str, audit_turn_id: str, include_trace: bool = True,
        include_bodies: bool = True,
    ) -> dict[str, object]:
        with self.connection() as connection:
            _require_access_manager(connection, actor_principal_id)
            turn = connection.execute(
                "SELECT * FROM bot_usage_turns WHERE audit_turn_id=%s",
                (audit_turn_id,),
            ).fetchone()
            if turn is None:
                raise KeyError("Usage turn not found.")
            messages = connection.execute(
                """
                SELECT sequence_no,message_text,is_steered,created_at
                FROM bot_usage_messages WHERE audit_turn_id=%s ORDER BY sequence_no
                """,
                (audit_turn_id,),
            ).fetchall()
            if not include_trace:
                return {"turn": dict(turn), "messages": [dict(row) for row in messages],
                        "tools": [], "events": [], "session_turns": []}
            tools = connection.execute(
                f"""
                SELECT tool_call_id,sequence_no,tool_name,arguments,
                       NULL AS response_payload,
                       status,rows_returned,response_bytes,has_more,next_cursor,
                       was_truncated,duration_ms,error_code,error_text,started_at,completed_at
                FROM bot_usage_tool_calls WHERE audit_turn_id=%s
                """,
                (audit_turn_id,),
            ).fetchall()
            # Full response retention is retired; history still exposes metadata.
            tools.sort(key=lambda row: (
                row["sequence_no"] is None,
                row["sequence_no"] if row["sequence_no"] is not None else 0,
                row["started_at"],
            ))
            for row in tools:
                row['evidence_url'] = None
                row['response_retained'] = False
            events = connection.execute(
                "SELECT * FROM bot_runtime_events WHERE audit_turn_id=%s ORDER BY occurred_at,sequence_no",
                (audit_turn_id,),
            ).fetchall()
            session_turns = connection.execute(
                """SELECT audit_turn_id,received_at,status FROM bot_usage_turns
                WHERE codex_thread_id=%s AND principal_id=%s AND conversation_id_hash=%s
                ORDER BY received_at,audit_turn_id""",
                (turn.get("codex_thread_id"), turn["principal_id"], turn["conversation_id_hash"]),
            ).fetchall() if turn.get("codex_thread_id") else []
        return {
            "turn": dict(turn),
            "events": [dict(row) for row in events],
            "session_turns": [dict(row) for row in session_turns],
            "messages": [dict(row) for row in messages],
            "tools": [dict(row) for row in tools],
        }

    def bot_tool_evidence(self, *, actor_principal_id: str, tool_call_id: str):
        with self.connection() as connection:
            _require_access_manager(connection, actor_principal_id)
            row = connection.execute(
                "SELECT response_payload FROM bot_usage_tool_calls WHERE tool_call_id=%s",
                (tool_call_id,),
            ).fetchone()
        if row is None:
            raise KeyError("Tool evidence not found")
        return row["response_payload"]

    def _customer_allowed(self, record_id: str, access: AccessGrant) -> bool:
        access_sql, access_parameters = _customer_access_clause(access, alias="customer")
        with self.connection() as connection:
            row = connection.execute(
                "SELECT 1 FROM customers customer WHERE record_id=%s AND "
                + access_sql,
                (record_id, *access_parameters),
            ).fetchone()
        return row is not None


def apply_migrations(database_url: str) -> list[int]:
    migration_root = files("customer360.intelligence_service").joinpath("migrations")
    migrations = sorted(
        item for item in migration_root.iterdir()
        if item.name.endswith(".sql") and item.name[:3].isdigit()
    )
    applied: list[int] = []
    with mysql_connection(database_url, autocommit=False) as connection:
        connection.execute(
            """
            CREATE TABLE IF NOT EXISTS customer360_schema_migrations (
                version INTEGER PRIMARY KEY,
                name VARCHAR(255) NOT NULL,
                checksum CHAR(64) NOT NULL,
                applied_at DATETIME(6) NOT NULL DEFAULT CURRENT_TIMESTAMP(6)
            )
            """
        )
        for resource in migrations:
            version = int(resource.name.split("_", 1)[0])
            script = resource.read_text(encoding="utf-8")
            checksum = hashlib.sha256(script.encode()).hexdigest()
            existing = connection.execute(
                "SELECT checksum FROM customer360_schema_migrations WHERE version=%s",
                (version,),
            ).fetchone()
            if existing is not None:
                if not hmac.compare_digest(str(existing["checksum"]), checksum):
                    raise RuntimeError(
                        f"Applied migration {version} no longer matches its checksum."
                    )
                continue
            execute_script(connection, script)
            connection.execute(
                "INSERT INTO customer360_schema_migrations (version,name,checksum) "
                "VALUES (%s,%s,%s)",
                (version, resource.name, checksum),
            )
            applied.append(version)
    return applied


def service_token_matches(expected: str, supplied: str) -> bool:
    return hmac.compare_digest(expected, supplied)


def _token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _validated_scopes(
    raw: Sequence[Mapping[str, str]], role: str
) -> list[tuple[str, str]]:
    if role not in VALID_ROLES:
        raise ValueError(f"Unsupported access role: {role}")
    if raw:
        values: list[tuple[str, str]] = []
        for item in raw:
            kind = str(item.get("kind") or "").strip()
            value = str(item.get("value") or "").strip()
            if kind not in {"all", "agent", "team"}:
                raise ValueError(f"Unsupported scope kind: {kind}")
            if kind == "all" and value:
                raise ValueError("all scope must not have a value")
            if kind != "all" and not value:
                raise ValueError(f"{kind} scope requires a value")
            values.append((kind, value))
        return list(dict.fromkeys(values))
    if role in {"qa", "manager", "stakeholder", "strategy_admin", "admin"}:
        return [("all", "")]
    raise ValueError(f"{role} requires explicit agent or team scopes")


def _upsert_principal(connection, value: PrincipalUpsert) -> None:
    if value.role not in VALID_ROLES:
        raise ValueError(f"Unsupported access role: {value.role}")
    permissions = set(value.permissions) or set(default_permissions(value.role))
    if not permissions:
        raise ValueError(f"No permissions are configured for role: {value.role}")
    scopes = _validated_scopes(value.scopes, value.role)
    connection.execute(
        """
        INSERT INTO principals (
            principal_id,display_name,role,active,access_expires_at,updated_at
        ) VALUES (%s,%s,%s,%s,%s,now())
        ON DUPLICATE KEY UPDATE
            display_name=VALUES(display_name),
            role=VALUES(role),
            active=VALUES(active),
            access_expires_at=VALUES(access_expires_at),
            updated_at=now()
        """,
        (
            value.principal_id,
            _optional_text(value.display_name),
            value.role,
            value.active,
            value.access_expires_at,
        ),
    )
    connection.execute(
        "DELETE FROM principal_permissions WHERE principal_id=%s",
        (value.principal_id,),
    )
    _executemany(
        connection,
        "INSERT INTO principal_permissions (principal_id,permission) VALUES (%s,%s)",
        [(value.principal_id, item) for item in sorted(permissions)],
    )
    connection.execute(
        "DELETE FROM principal_scopes WHERE principal_id=%s",
        (value.principal_id,),
    )
    _executemany(
        connection,
        "INSERT INTO principal_scopes (principal_id,scope_kind,scope_value) "
        "VALUES (%s,%s,%s)",
        [(value.principal_id, kind, scope) for kind, scope in scopes],
    )


def _issue_session(connection, principal_id: str, ttl_seconds: int) -> IssuedSession:
    principal = connection.execute(
        """
        SELECT active,access_expires_at FROM principals
        WHERE principal_id=%s
        """,
        (principal_id,),
    ).fetchone()
    now = datetime.now(timezone.utc)
    if principal is None or not bool(principal["active"]):
        raise KeyError("Unknown or inactive principal.")
    access_expires_at = principal["access_expires_at"]
    if access_expires_at is not None and access_expires_at <= now:
        raise KeyError("Principal access has expired.")
    token = secrets.token_urlsafe(48)
    expires = now + timedelta(seconds=ttl_seconds)
    if access_expires_at is not None:
        expires = min(expires, access_expires_at)
    connection.execute(
        """
        INSERT INTO retrieval_sessions (token_hash,principal_id,expires_at)
        VALUES (%s,%s,%s)
        """,
        (_token_hash(token), principal_id, expires),
    )
    return IssuedSession(token, principal_id, expires)


def _grant_subject(
    connection,
    *,
    actor_principal_id: str,
    subject: DirectAccessSubject,
    action_url: str | None,
    queue_notification: bool = True,
    create_only: bool = False,
) -> str:
    corp_id = _required_text(subject.corp_id, "corp_id")
    staff_id = _required_text(subject.staff_id, "staff_id")
    crm_username = _optional_text(subject.crm_username)
    if crm_username:
        crm_username = _canonical_crm_username(connection, crm_username)
    scopes = list(subject.scopes)
    if subject.role == "agent":
        if not crm_username:
            raise ValueError("Agent access requires a CRM username.")
        if not scopes:
            scopes = [{"kind": "agent", "value": crm_username}]
    principal_id = _dingtalk_principal_id(corp_id, staff_id)
    existing_identity = connection.execute(
        """
        SELECT principal_id FROM dingtalk_identities
        WHERE corp_id=%s AND staff_id=%s
        """,
        (corp_id, staff_id),
    ).fetchone()
    if create_only:
        if existing_identity is not None:
            raise ValueError("This employee already has an account. Existing access was not changed.")
        try:
            # Reserve the unique identity inside the grant transaction. Concurrent
            # submissions cannot both create an account or queue welcome messages.
            connection.execute(
                "INSERT INTO principals (principal_id, role, active) VALUES (%s,%s,TRUE)",
                (principal_id, subject.role),
            )
        except IntegrityError as error:
            if error.errno != 1062:
                raise
            raise ValueError("This employee already has an account. Existing access was not changed.") from error
    if existing_identity is not None:
        principal_id = str(existing_identity["principal_id"])
    if crm_username:
        conflict = connection.execute(
            """
            SELECT principal_id FROM dingtalk_identities
            WHERE lower(crm_username)=lower(%s) AND principal_id<>%s
            """,
            (crm_username, principal_id),
        ).fetchone()
        if conflict is not None:
            raise ValueError("CRM username is already linked to another DingTalk user.")
    _upsert_principal(
        connection,
        PrincipalUpsert(
            principal_id=principal_id,
            display_name=subject.display_name,
            role=subject.role,
            permissions=subject.permissions,
            scopes=scopes,
            active=subject.active,
            access_expires_at=subject.access_expires_at,
        ),
    )
    if subject.chat_enabled is not None:
        connection.execute("UPDATE principals SET chat_enabled=%s WHERE principal_id=%s",
                           (subject.chat_enabled, principal_id))
    chat_enabled = bool(connection.execute(
        "SELECT chat_enabled FROM principals WHERE principal_id=%s", (principal_id,)
    ).fetchone()["chat_enabled"])
    connection.execute(
        """
        INSERT INTO dingtalk_identities (
            corp_id,staff_id,principal_id,display_name,crm_username,updated_at
        ) VALUES (%s,%s,%s,%s,%s,now())
        ON DUPLICATE KEY UPDATE
            principal_id=VALUES(principal_id),
            display_name=VALUES(display_name),
            crm_username=VALUES(crm_username),
            updated_at=now()
        """,
        (
            corp_id, staff_id, principal_id,
            _optional_text(subject.display_name), crm_username,
        ),
    )
    connection.execute(
        "UPDATE retrieval_sessions SET revoked_at=now() "
        "WHERE principal_id=%s AND revoked_at IS NULL",
        (principal_id,),
    )
    _audit(
        connection,
        actor_principal_id=actor_principal_id,
        target_principal_id=principal_id,
        event_type="direct_access_granted",
        details={
            "role": subject.role,
            "scopes": scopes,
            "active": subject.active,
            "chat_enabled": chat_enabled,
            "access_expires_at": (
                subject.access_expires_at.isoformat()
                if subject.access_expires_at else None
            ),
        },
    )
    if create_only:
        connection.execute(
            "UPDATE access_requests SET status='approved',decided_by=%s,"
            "decided_at=now(),updated_at=now(),decision_note=%s "
            "WHERE corp_id=%s AND staff_id=%s AND status='pending'",
            (actor_principal_id, "Granted through administrator employee selection.", corp_id, staff_id),
        )
    if queue_notification:
        _queue_notification(
            connection,
            corp_id=corp_id,
            staff_id=staff_id,
            event_type="access_ready" if chat_enabled else "access_reports_ready",
            title="Customer360 access is ready",
            message="Your Customer360 access is ready.",
            action_url=action_url,
        )
    return principal_id


def _require_access_manager(connection, principal_id: str) -> None:
    _require_permission(connection, principal_id, ACCESS_MANAGE_PERMISSION)


def _require_permission(connection, principal_id: str, permission: str) -> None:
    row = connection.execute(
        """
        SELECT 1
        FROM principals principal
        JOIN principal_permissions permission
          ON permission.principal_id=principal.principal_id
        WHERE principal.principal_id=%s
          AND principal.active=TRUE
          AND (principal.access_expires_at IS NULL OR principal.access_expires_at>now())
          AND permission.permission=%s
        """,
        (principal_id, permission),
    ).fetchone()
    if row is None:
        raise PermissionError(f"Missing permission: {permission}")


def _runtime_asset_id(value: str) -> str:
    normalized = str(value or "").strip().lower()
    if not normalized or len(normalized) > 120:
        raise ValueError("Runtime asset ID must contain 1 to 120 characters.")
    if any(character not in (string.ascii_lowercase + string.digits + "-_") for character in normalized):
        raise ValueError(
            "Runtime asset ID may contain lowercase letters, numbers, hyphens, and underscores."
        )
    return normalized


def _audit(
    connection,
    *,
    actor_principal_id: str | None,
    target_principal_id: str | None,
    event_type: str,
    details: Mapping[str, object],
) -> None:
    connection.execute(
        """
        INSERT INTO access_audit_events (
            actor_principal_id,target_principal_id,event_type,details
        ) VALUES (%s,%s,%s,%s)
        """,
        (actor_principal_id, target_principal_id, event_type, dict(details)),
    )


def _queue_notification(
    connection,
    *,
    corp_id: str,
    staff_id: str,
    event_type: str,
    title: str,
    message: str,
    action_url: str | None,
) -> None:
    connection.execute(
        """
        INSERT INTO access_notification_outbox (
            corp_id,staff_id,event_type,title,message,action_url
        ) VALUES (%s,%s,%s,%s,%s,%s)
        """,
        (corp_id, staff_id, event_type, title, message, _optional_text(action_url)),
    )


def _dingtalk_principal_id(corp_id: str, staff_id: str) -> str:
    digest = hashlib.sha256(f"{corp_id}\0{staff_id}".encode()).hexdigest()[:32]
    return f"dingtalk:{digest}"


def _required_text(value: object, label: str) -> str:
    text = str(value or "").strip()
    if not text:
        raise ValueError(f"{label} must not be empty")
    return text


def _optional_text(value: object) -> str | None:
    text = str(value or "").strip()
    return text or None


def _canonical_crm_username(connection, value: str) -> str:
    submitted = _required_text(value, "crm_username")
    variants = connection.execute(
        """
        SELECT owner FROM (
            SELECT DISTINCT primary_owner AS owner FROM customers
            WHERE primary_owner IS NOT NULL AND lower(primary_owner)=lower(%s)
            UNION
            SELECT DISTINCT secondary_owner AS owner FROM customers
            WHERE secondary_owner IS NOT NULL AND lower(secondary_owner)=lower(%s)
        ) matched
        ORDER BY owner
        """,
        (submitted, submitted),
    ).fetchall()
    if len(variants) == 1:
        return str(variants[0]["owner"])
    if not variants:
        raise ValueError(
            "CRM Handler was not found. Check the spelling and try again."
        )
    raise ValueError(
        "CRM Handler has multiple case variants. Contact the Customer360 administrator."
    )


def _crm_ownership_facts(connection, crm_username: str) -> dict[str, object]:
    row = connection.execute(
        """
        SELECT
            SUM(CASE WHEN primary_owner=%s THEN 1 ELSE 0 END) AS primary_owner,
            SUM(CASE WHEN secondary_owner=%s THEN 1 ELSE 0 END) AS secondary_owner
        FROM customers
        """,
        (crm_username, crm_username),
    ).fetchone()
    primary_owner_teams = connection.execute(
        "SELECT DISTINCT primary_owner_team AS team_name FROM customers "
        "WHERE primary_owner=%s AND primary_owner_team IS NOT NULL "
        "AND TRIM(primary_owner_team)<>'' ORDER BY primary_owner_team",
        (crm_username,),
    ).fetchall()
    secondary_owner_teams = connection.execute(
        "SELECT DISTINCT secondary_owner_team AS team_name FROM customers "
        "WHERE secondary_owner=%s AND secondary_owner_team IS NOT NULL "
        "AND TRIM(secondary_owner_team)<>'' ORDER BY secondary_owner_team",
        (crm_username,),
    ).fetchall()
    primary_names = [str(item["team_name"]) for item in primary_owner_teams]
    secondary_names = [str(item["team_name"]) for item in secondary_owner_teams]
    return {
        "primary_owner": int(row["primary_owner"] or 0),
        "secondary_owner": int(row["secondary_owner"] or 0),
        "primary_owner_teams": primary_names,
        "secondary_owner_teams": secondary_names,
        "teams": sorted(set(primary_names) | set(secondary_names)),
    }


def _dimension_row_value(row: Mapping[str, object]) -> object:
    for key in (
        "value_text", "value_number", "value_boolean", "value_date",
        "value_timestamp", "value_json",
    ):
        if row.get(key) is not None:
            return row[key]
    return None


def _dimensions_by_entity(
    rows: Sequence[Mapping[str, object]],
) -> dict[str, dict[str, object]]:
    result: dict[str, dict[str, object]] = {}
    for row in rows:
        entity_id = str(row["entity_id"])
        value = _dimension_row_value(row)
        if isinstance(value, str) and str(row.get("field_key")) and row.get("value_json") is not None:
            value = _json_value(value)
        result.setdefault(entity_id, {})[str(row["field_key"])] = value
    return result


def _normalized_row(
    row: Mapping[str, object], *, json_fields: set[str] | None = None
) -> dict[str, object]:
    result = dict(row)
    for field in json_fields or set():
        result[field] = _json_value(result.get(field))
    return result


def _json_value(value: object) -> object:
    if value is None:
        return {}
    if isinstance(value, str):
        try:
            return json.loads(value)
        except json.JSONDecodeError:
            return value
    return value


def _customer_access_clause(
    access: AccessGrant, *, alias: str
) -> tuple[str, tuple[object, ...]]:
    from .query import _customer_scope
    clause, values = _customer_scope(access, alias=alias)
    return clause, tuple(values)


def _executemany(connection, statement: str, values: Sequence[Sequence[object]]) -> None:
    if not values:
        return
    connection.executemany(statement, values)

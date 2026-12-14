from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime, timezone
from typing import Any, Awaitable, Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import quote
from urllib.request import Request, urlopen


class IntelligenceClientError(RuntimeError):
    def __init__(self, message: str, *, retryable: bool = False) -> None:
        super().__init__(message)
        self.retryable = retryable


@dataclass(frozen=True)
class RetrievalAccess:
    principal_id: str
    role: str
    token: str
    expires_at: str
    display_name: str | None = None
    crm_username: str | None = None
    workspace_id: str | None = None
    workflow_id: str | None = None
    permissions: frozenset[str] = frozenset()


async def refresh_retrieval_access(
    access: RetrievalAccess,
    refresh: Callable[[], Awaitable[RetrievalAccess]] | None,
) -> RetrievalAccess:
    """Renew on use, through the original identity resolver, never on denial.

    The API remains authoritative for current permissions and ownership. Leave
    enough margin for dispatch; do not replay a tool after an authorization error.
    """
    if refresh is None:
        return access
    expires = datetime.fromisoformat(access.expires_at.replace("Z", "+00:00"))
    if expires.tzinfo is None:
        expires = expires.replace(tzinfo=timezone.utc)
    if (expires - datetime.now(timezone.utc)).total_seconds() > 30:
        return access
    renewed = await refresh()
    if renewed.principal_id != access.principal_id:
        raise IntelligenceClientError("Customer360 identity changed during the request.")
    return renewed


@dataclass(frozen=True)
class AccessResolution:
    status: str
    access: RetrievalAccess | None = None
    request_id: str | None = None
    access_expires_at: str | None = None
    chat_enabled: bool = True


@dataclass(frozen=True)
class AccessNotification:
    notification_id: int
    staff_id: str
    event_type: str
    title: str
    message: str
    action_url: str | None = None
    attempts: int = 0


class IntelligenceClient:
    """Internal client for identity resolution and scoped retrieval.

    The service credential is used only for identity/session operations. Every
    data request uses the short-lived retrieval token issued for the resolved
    DingTalk principal, so the database remains the authorization boundary.
    """

    def __init__(
        self,
        *,
        base_url: str,
        service_token: str,
        timeout_seconds: int = 60,
        query_timeout_seconds: int = 180,
        opener: Callable[..., object] = urlopen,
    ) -> None:
        self.base_url = base_url.rstrip("/")
        self._service_token = service_token.strip()
        self.timeout_seconds = timeout_seconds
        self.query_timeout_seconds = query_timeout_seconds
        self._opener = opener
        self._tool_contract_cache: list[dict[str, object]] | None = None
        if not self.base_url:
            raise ValueError("The intelligence API URL must not be empty.")
        if len(self._service_token) < 32:
            raise ValueError("The intelligence service token is invalid.")

    def dws_identity(self, principal_id: str, *, requester_staff_id: str = "") -> dict[str, object]:
        return self._request("POST", "/internal/v1/dws/identity", service=True,
                             payload={"principal_id": principal_id, "requester_staff_id": requester_staff_id})

    def tool_contract(self, *, force_reload: bool = False) -> list[dict[str, object]]:
        if self._tool_contract_cache is not None and not force_reload:
            return self._tool_contract_cache
        payload = self._request("GET", "/internal/v1/tool-contract", service=True)
        tools = payload.get("tools")
        if not isinstance(tools, list) or not all(
            isinstance(item, Mapping) for item in tools
        ):
            raise IntelligenceClientError("The Customer360 tool contract is invalid.")
        self._tool_contract_cache = [dict(item) for item in tools]
        return self._tool_contract_cache

    def runtime_assets(self) -> list[dict[str, object]]:
        payload = self._request("GET", "/internal/v1/runtime-assets", service=True)
        assets = payload.get("assets")
        if not isinstance(assets, list) or not all(
            isinstance(item, Mapping) for item in assets
        ):
            raise IntelligenceClientError("The runtime asset response is invalid.")
        return [dict(item) for item in assets]

    def jev_tool_contract(self, access: RetrievalAccess) -> list[dict[str, object]]:
        return self._request("GET", "/v2/jev/tool-contract", access=access).get("tools", [])

    def jev_evaluate(self, arguments, access: RetrievalAccess, **audit) -> dict[str, object]:
        # Bounded provider calls for 20 items / 4 lanes; a disconnect is not an
        # automatic replay. Backend caches completed/uncertain attempts durably.
        return self._request("POST", "/v2/jev/evaluate", access=access,
                             payload=arguments, timeout_seconds=360, **audit)

    def resolve_dingtalk_access(
        self,
        *,
        corp_id: str,
        staff_id: str,
        display_name: str | None = None,
    ) -> AccessResolution:
        payload = self._request(
            "POST",
            "/internal/v1/access/resolve",
            service=True,
            payload={
                "corp_id": corp_id,
                "staff_id": staff_id,
                "display_name": display_name,
            },
        )
        return _access_resolution(payload)

    def issue_group_access(self, corp_id: str, conversation_id: str) -> RetrievalAccess:
        payload = self._request(
            "POST",
            "/internal/v1/access/groups/resolve",
            service=True,
            payload={"corp_id": corp_id, "conversation_id": conversation_id},
        )
        return RetrievalAccess(
            principal_id=str(payload["principal_id"]),
            role="group",
            token=str(payload["token"]),
            expires_at=_iso(payload.get("expires_at")),
        )

    def access_notifications(
        self, *, min_notification_id: int = 1, limit: int = 20
    ) -> list[AccessNotification]:
        payload = self._request(
            "GET",
            "/internal/v1/access/notifications"
            f"?min_notification_id={min_notification_id}&limit={limit}",
            service=True,
        )
        values = payload.get("notifications", [])
        if not isinstance(values, list):
            raise IntelligenceClientError(
                "The access notification response is invalid."
            )
        notifications: list[AccessNotification] = []
        for value in values:
            if not isinstance(value, Mapping):
                raise IntelligenceClientError(
                    "The access notification response is invalid."
                )
            notifications.append(
                AccessNotification(
                    notification_id=int(value["notification_id"]),
                    staff_id=str(value["staff_id"]),
                    event_type=str(value["event_type"]),
                    title=str(value["title"]),
                    message=str(value["message"]),
                    action_url=_optional(value.get("action_url")),
                    attempts=int(value.get("attempts") or 0),
                )
            )
        return notifications

    def record_access_notification_delivery(
        self,
        notification_id: int,
        *,
        delivered: bool,
        error: str | None = None,
    ) -> dict[str, object]:
        return self._request(
            "POST",
            f"/internal/v1/access/notifications/{notification_id}/delivery",
            service=True,
            payload={"delivered": delivered, "error": error},
        )

    def start_usage_turn(self, payload: Mapping[str, object]) -> dict[str, object]:
        return self._request(
            "POST", "/internal/v1/usage/turns", service=True, payload=payload
        )

    def append_usage_message(
        self, audit_turn_id: str, payload: Mapping[str, object]
    ) -> dict[str, object]:
        return self._request(
            "POST",
            "/internal/v1/usage/turns/" + quote(audit_turn_id, safe="") + "/messages",
            service=True,
            payload=payload,
        )

    def update_usage_runtime(
        self, audit_turn_id: str, payload: Mapping[str, object]
    ) -> dict[str, object]:
        return self._request(
            "POST",
            "/internal/v1/usage/turns/" + quote(audit_turn_id, safe="") + "/runtime",
            service=True,
            payload=payload,
        )

    def append_runtime_events(
        self, audit_turn_id: str, payload: Mapping[str, object]
    ) -> dict[str, object]:
        return self._request(
            "POST",
            "/internal/v1/usage/turns/" + quote(audit_turn_id, safe="") + "/events",
            service=True, payload=payload,
        )

    def complete_usage_turn(
        self, audit_turn_id: str, payload: Mapping[str, object]
    ) -> dict[str, object]:
        return self._request(
            "POST",
            "/internal/v1/usage/turns/" + quote(audit_turn_id, safe="") + "/complete",
            service=True,
            payload=payload,
        )

    def data_catalog(self, access: RetrievalAccess) -> dict[str, object]:
        return self._request("GET", "/v2/catalog", access=access)

    def customers_get(
        self,
        customer_ids: list[str],
        access: RetrievalAccess,
        *,
        reference_month: str | None = None,
        audit_turn_id: str | None = None,
        tool_call_id: str | None = None,
    ) -> dict[str, object]:
        return self._request(
            "POST",
            "/v2/customers/get",
            access=access,
            payload={"customer_ids": customer_ids, **({"reference_month": reference_month} if reference_month else {})},
            audit_turn_id=audit_turn_id,
            tool_call_id=tool_call_id,
        )

    def calls_get(
        self,
        call_ids: list[str],
        include: list[str],
        access: RetrievalAccess,
        *,
        audit_turn_id: str | None = None,
        tool_call_id: str | None = None,
    ) -> dict[str, object]:
        return self._request(
            "POST",
            "/v2/calls/get",
            access=access,
            payload={"call_ids": call_ids, "include": include},
            audit_turn_id=audit_turn_id,
            tool_call_id=tool_call_id,
        )

    def query(
        self,
        payload: Mapping[str, object],
        access: RetrievalAccess,
        *,
        audit_turn_id: str | None = None,
        tool_call_id: str | None = None,
    ) -> dict[str, object]:
        return self._request(
            "POST", "/v2/query", access=access, payload=payload,
            audit_turn_id=audit_turn_id, tool_call_id=tool_call_id,
            timeout_seconds=self.query_timeout_seconds,
        )

    def stream_query(self, payload, access, *, operation_id, on_frame,
                     all_pages=False, audit_turn_id=None, tool_call_id=None):
        return self._stream_retrieval("/v2/query/stream", payload, access, operation_id=operation_id,
            on_frame=on_frame, all_pages=all_pages, audit_turn_id=audit_turn_id, tool_call_id=tool_call_id)

    def stream_customers(self, payload, access, **options):
        return self._stream_retrieval("/v2/customers/get/stream", payload, access, **options)

    def stream_calls(self, payload, access, **options):
        return self._stream_retrieval("/v2/calls/get/stream", payload, access, **options)

    def _stream_retrieval(self, path, payload, access, *, operation_id, on_frame, all_pages=False,
                          audit_turn_id=None, tool_call_id=None):
        """Socket-idle timeout only; SQL heartbeats keep legitimate work alive."""
        headers = {"Content-Type":"application/json", "Accept":"application/x-ndjson",
                   "Authorization":"Bearer " + access.token,
                   "X-Customer360-Operation-ID":operation_id,
                   "X-Customer360-All-Pages":"true" if all_pages else "false"}
        if audit_turn_id:
            headers["X-Customer360-Audit-Turn-ID"] = audit_turn_id
        if tool_call_id:
            headers["X-Customer360-Tool-Call-ID"] = tool_call_id
        request = Request(self.base_url + path,
                          data=json.dumps(payload).encode(), headers=headers, method="POST")
        ended = False
        try:
            with self._opener(request, timeout=self.timeout_seconds) as response:
                for line in response:
                    frame = json.loads(line)
                    if not isinstance(frame, dict):
                        raise ValueError("Invalid query stream")
                    on_frame(frame)
                    if frame.get("type") == "end":
                        ended = True
                        break
        except HTTPError as error:
            raise IntelligenceClientError(f"Retrieval rejected ({error.code}): {_http_error_detail(error)}") from error
        except (URLError, TimeoutError, OSError, ValueError) as error:
            raise IntelligenceClientError(
                "Retrieval connection was interrupted. Cancellation must settle before retrying; "
                f"retrieval_id={operation_id}.", retryable=False) from error
        if not ended:
            raise IntelligenceClientError("Retrieval ended without completion confirmation; "
                                          f"retrieval_id={operation_id}.", retryable=False)

    def cancel_query(self, operation_id, access):
        return self._request("POST", "/v2/query/stream/" + quote(operation_id, safe="") + "/cancel",
                             access=access, payload={}, timeout_seconds=15)

    def authorize_query(self, operation_id, access):
        return self._request("POST", "/v2/query/stream/" + quote(operation_id, safe="") + "/authorize",
                             access=access, payload={}, timeout_seconds=15)

    def memory_get(
        self,
        paths: list[str],
        access: RetrievalAccess,
        *,
        audit_turn_id: str | None = None,
        tool_call_id: str | None = None,
    ) -> dict[str, object]:
        return self._request(
            "POST",
            "/v2/memory/get",
            access=access,
            payload={"paths": paths},
            audit_turn_id=audit_turn_id,
            tool_call_id=tool_call_id,
        )

    def memory_put(
        self,
        documents: list[dict[str, object]],
        access: RetrievalAccess,
        *,
        audit_turn_id: str | None = None,
        tool_call_id: str | None = None,
    ) -> dict[str, object]:
        return self._request(
            "POST",
            "/v2/memory/put",
            access=access,
            payload={"documents": documents},
            audit_turn_id=audit_turn_id,
            tool_call_id=tool_call_id,
        )

    def automation_run_state(
        self,
        payload: Mapping[str, object],
        access: RetrievalAccess,
        *,
        audit_turn_id: str | None = None,
        tool_call_id: str | None = None,
    ) -> dict[str, object]:
        return self._request(
            "POST",
            "/v2/automation/run-state",
            access=access,
            payload=payload,
            audit_turn_id=audit_turn_id,
            tool_call_id=tool_call_id,
        )

    def automation_deliver(
        self,
        access: RetrievalAccess,
        *,
        audit_turn_id: str | None = None,
        tool_call_id: str | None = None,
    ) -> dict[str, object]:
        return self._request(
            "POST",
            "/v2/automation/deliver",
            access=access,
            payload={},
            audit_turn_id=audit_turn_id,
            tool_call_id=tool_call_id,
        )

    def report_codex_status(self, value: Mapping[str, object]) -> dict[str, object]:
        return self._request("PUT", "/internal/v1/codex-status/bot",
                             service=True, payload=value, timeout_seconds=15)

    def _request(
        self,
        method: str,
        path: str,
        *,
        service: bool = False,
        access: RetrievalAccess | None = None,
        payload: Mapping[str, object] | None = None,
        audit_turn_id: str | None = None,
        tool_call_id: str | None = None,
        timeout_seconds: int | None = None,
    ) -> dict[str, object]:
        token = self._service_token if service else access.token if access else ""
        if not token:
            raise IntelligenceClientError("A scoped retrieval token is required.")
        body = None
        headers = {
            "Accept": "application/json",
            "Authorization": f"Bearer {token}",
        }
        if audit_turn_id:
            headers["X-Customer360-Audit-Turn-ID"] = audit_turn_id
        if tool_call_id:
            headers["X-Customer360-Tool-Call-ID"] = tool_call_id
        if payload is not None:
            body = json.dumps(
                payload, ensure_ascii=False, separators=(",", ":")
            ).encode("utf-8")
            headers["Content-Type"] = "application/json"
        request = Request(
            self.base_url + path,
            data=body,
            headers=headers,
            method=method,
        )
        try:
            with self._opener(
                request, timeout=self.timeout_seconds if timeout_seconds is None else timeout_seconds
            ) as response:
                value = json.loads(response.read().decode("utf-8"))
        except HTTPError as error:
            detail = _http_error_detail(error)
            raise IntelligenceClientError(
                f"Intelligence API rejected the request ({error.code}): {detail}",
                retryable=error.code in {408, 429, 500, 502, 503, 504},
            ) from error
        except (URLError, TimeoutError, OSError, json.JSONDecodeError) as error:
            raise IntelligenceClientError(
                "The Customer360 intelligence service is unavailable.", retryable=True,
            ) from error
        if not isinstance(value, dict):
            raise IntelligenceClientError(
                "The Customer360 intelligence service returned an invalid response."
            )
        return value


def _access_resolution(payload: Mapping[str, object]) -> AccessResolution:
    status = str(payload.get("status") or "unknown")
    access = None
    if status == "active":
        access = RetrievalAccess(
            principal_id=str(payload["principal_id"]),
            role=str(payload["role"]),
            token=str(payload["retrieval_token"]),
            expires_at=_iso(payload.get("retrieval_expires_at")),
            display_name=_optional(payload.get("display_name")),
            crm_username=_optional(payload.get("crm_username")),
            permissions=frozenset(str(p) for p in payload.get("permissions", [])),
        )
    return AccessResolution(
        status=status,
        access=access,
        chat_enabled=bool(payload.get("chat_enabled", True)),
        request_id=_optional(payload.get("request_id")),
        access_expires_at=_optional(payload.get("access_expires_at")),
    )


def _optional(value: object) -> str | None:
    text = str(value).strip() if value is not None else ""
    return text or None


def _iso(value: object) -> str:
    if isinstance(value, datetime):
        return value.isoformat()
    return str(value or "")


def _http_error_detail(error: HTTPError) -> str:
    try:
        payload: Any = json.loads(error.read().decode("utf-8"))
    except (OSError, UnicodeError, json.JSONDecodeError):
        return str(error.reason or "request rejected")[:300]
    if isinstance(payload, dict):
        return str(payload.get("detail") or payload)[:300]
    return str(payload)[:300]

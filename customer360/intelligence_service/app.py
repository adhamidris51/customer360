from __future__ import annotations

from datetime import datetime, timezone
import json
import logging
import time
import uuid

from contextlib import asynccontextmanager
from fastapi import Depends, FastAPI, Header, HTTPException, Request, status
from fastapi.encoders import jsonable_encoder
from fastapi.middleware.gzip import GZipMiddleware

from .access import AccessGrant
from .access_ui import register_access_ui
from .automation_models import RunStateRequest
from .config import IntelligenceServiceSettings
from .database import IntelligenceDatabase, service_token_matches, _token_hash
from .models import (
    GroupAccessResolve,
    AccessRequestDecision,
    AccessResolveRequest,
    AccessRequestCreate,
    BotUsageMessageCreate,
    BotUsageRuntimeUpdate,
    BotRuntimeEvents,
    BotUsageTurnComplete,
    BotUsageTurnStart,
    CallsGetRequest,
    CustomersGetRequest,
    DirectAccessGrant,
    MemoryGetRequest,
    MemoryPutRequest,
    NotificationDelivery,
    PrincipalStatusUpdate,
    PrincipalUpsert,
    QueryRequest,
    RetrievalSessionRequest,
)
from .query import QueryContractError
from .tool_contract import build_tool_contract


LOGGER = logging.getLogger(__name__)


def create_app(
    settings: IntelligenceServiceSettings | None = None,
    *,
    database: IntelligenceDatabase | None = None,
    dingtalk_sso_client: object | None = None,
) -> FastAPI:
    configured = settings or IntelligenceServiceSettings.from_env()
    store = database or IntelligenceDatabase(configured)

    @asynccontextmanager
    async def lifespan(_: FastAPI):
        store.open()
        import asyncio
        from contextlib import suppress
        from .jev_routes import maintenance
        jev = app.state.jev
        cleanup = asyncio.create_task(maintenance(jev)) if jev else None
        try:
            yield
        finally:
            if cleanup:
                cleanup.cancel()
                with suppress(asyncio.CancelledError):
                    await cleanup
            if jev:
                await asyncio.to_thread(jev.close)
            store.close()

    app = FastAPI(
        title="Customer360 Intelligence API",
        version="1.0.0",
        description=(
            "Authorized customer, call, event, and analytical retrieval for the "
            "Customer360 DingTalk assistant. Raw database access is never exposed."
        ),
        lifespan=lifespan,
    )
    app.state.database = store
    app.state.settings = configured
    app.add_middleware(GZipMiddleware, minimum_size=1024)
    register_access_ui(
        app,
        configured,
        store,
        dingtalk_sso_client=dingtalk_sso_client,
    )

    @app.middleware("http")
    async def response_safety(request: Request, call_next):
        response = await call_next(request)
        response.headers["Cache-Control"] = "no-store"
        response.headers["X-Content-Type-Options"] = "nosniff"
        return response

    def retrieval_access(
        authorization: str | None = Header(default=None),
    ) -> AccessGrant:
        token = _bearer_token(authorization)
        try:
            return store.access_for_session(token)
        except PermissionError as error:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=str(error),
            ) from error

    def service_access(
        authorization: str | None = Header(default=None),
    ) -> None:
        supplied = _bearer_token(authorization)
        if not service_token_matches(configured.service_token, supplied):
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="Service authentication failed.",
            )

    from .query_stream import register as register_query_stream
    register_query_stream(app, store, retrieval_access)

    from .detail_views import register as register_detail_views
    register_detail_views(app, store, service_access, configured.detail_views_base_url)

    from .card_bank_routes import register as register_card_banks
    register_card_banks(app, store, service_access, configured.detail_views_base_url)

    from .dws_routes import register_dws_access
    register_dws_access(app, store, service_access)

    @app.post("/internal/v1/access/groups/resolve", dependencies=[Depends(service_access)])
    def resolve_group(value: GroupAccessResolve):
        from .group_access import GroupAccessStore
        if value.corp_id != configured.dingtalk_corp_id:
            raise HTTPException(status_code=403, detail="Organization is not authorized.")
        try:
            session = GroupAccessStore(store).resolve(value.corp_id, value.conversation_id)
            return {"principal_id": session.principal_id, "token": session.token,
                    "expires_at": session.expires_at}
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error

    from .routing import register as register_routing
    register_routing(app, store, service_access)

    from .automation_routes import register_worker
    register_worker(app, store, service_access)
    from .codex_status import register_worker as register_codex_status
    register_codex_status(app, store, service_access)

    @app.get("/health")
    def health() -> dict[str, object]:
        try:
            store.check()
        except Exception as error:
            raise HTTPException(
                status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
                detail="Database is unavailable.",
            ) from error
        return {"status": "ok", "database": "ready"}

    @app.post("/internal/v1/principals", dependencies=[Depends(service_access)])
    def upsert_principal(value: PrincipalUpsert) -> dict[str, object]:
        try:
            store.upsert_principal(value)
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {"status": "ready", "principal_id": value.principal_id}

    @app.post(
        "/internal/v1/access/resolve",
        dependencies=[Depends(service_access)],
    )
    def resolve_access(value: AccessResolveRequest) -> dict[str, object]:
        try:
            return store.resolve_dingtalk_access(
                value, configured.session_ttl_seconds
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @app.post(
        "/internal/v1/access/requests",
        dependencies=[Depends(service_access)],
    )
    def create_access_request(
        value: AccessRequestCreate,
    ) -> dict[str, object]:
        try:
            return store.create_access_request(value)
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @app.get(
        "/internal/v1/access/options",
        dependencies=[Depends(service_access)],
    )
    def access_options(actor_principal_id: str) -> dict[str, object]:
        try:
            return store.access_options(actor_principal_id=actor_principal_id)
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error

    @app.get(
        "/internal/v1/access/requests",
        dependencies=[Depends(service_access)],
    )
    def list_access_requests(
        actor_principal_id: str,
        request_status: str = "pending",
    ) -> dict[str, object]:
        try:
            rows = store.list_access_requests(
                actor_principal_id=actor_principal_id,
                request_status=request_status,
            )
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {"status": request_status, "count": len(rows), "requests": rows}

    @app.post(
        "/internal/v1/access/requests/{request_id}/decision",
        dependencies=[Depends(service_access)],
    )
    def decide_access_request(
        request_id: str, value: AccessRequestDecision
    ) -> dict[str, object]:
        try:
            return store.decide_access_request(request_id, value)
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @app.post(
        "/internal/v1/access/grants",
        dependencies=[Depends(service_access)],
    )
    def grant_direct_access(value: DirectAccessGrant) -> dict[str, object]:
        try:
            rows = store.grant_direct_access(value)
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error
        return {
            "count": len(rows),
            "grants": rows,
            "notifications": "queued" if value.notify else "suppressed",
        }

    @app.get(
        "/internal/v1/access/principals",
        dependencies=[Depends(service_access)],
    )
    def list_principals(
        actor_principal_id: str, limit: int = 200
    ) -> dict[str, object]:
        try:
            rows = store.list_principals(
                actor_principal_id=actor_principal_id, limit=limit
            )
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {"count": len(rows), "principals": rows}

    @app.post(
        "/internal/v1/access/principals/{principal_id}/status",
        dependencies=[Depends(service_access)],
    )
    def update_principal_status(
        principal_id: str, value: PrincipalStatusUpdate
    ) -> dict[str, object]:
        try:
            return store.update_principal_status(principal_id, value)
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @app.get(
        "/internal/v1/access/notifications",
        dependencies=[Depends(service_access)],
    )
    def list_access_notifications(
        min_notification_id: int = 1, limit: int = 100
    ) -> dict[str, object]:
        try:
            rows = store.list_access_notifications(
                min_notification_id=min_notification_id, limit=limit
            )
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {"count": len(rows), "notifications": rows}

    @app.post(
        "/internal/v1/access/notifications/{notification_id}/delivery",
        dependencies=[Depends(service_access)],
    )
    def record_notification_delivery(
        notification_id: int, value: NotificationDelivery
    ) -> dict[str, object]:
        try:
            return store.record_notification_delivery(notification_id, value)
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @app.post(
        "/internal/v1/retrieval-sessions",
        dependencies=[Depends(service_access)],
    )
    def issue_session(value: RetrievalSessionRequest) -> dict[str, object]:
        ttl = value.ttl_seconds or configured.session_ttl_seconds
        try:
            issued = store.issue_session(value.principal_id, ttl)
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        return {
            "token": issued.token,
            "principal_id": issued.principal_id,
            "expires_at": issued.expires_at,
        }

    @app.get(
        "/internal/v1/tool-contract",
        dependencies=[Depends(service_access)],
    )
    def tool_contract() -> dict[str, object]:
        return build_tool_contract(
            store.catalog(),
            default_page_size=configured.query_default_page_size,
            max_page_size=configured.query_max_page_size,
        )

    @app.get(
        "/internal/v1/runtime-assets",
        dependencies=[Depends(service_access)],
    )
    def published_runtime_assets() -> dict[str, object]:
        assets = store.published_runtime_assets()
        return {"schema_version": "1.0", "assets": assets}

    from .skill_control import register as register_skill_control
    register_skill_control(app, store, service_access)

    @app.post(
        "/internal/v1/usage/turns",
        dependencies=[Depends(service_access)],
    )
    def start_usage_turn(value: BotUsageTurnStart) -> dict[str, object]:
        try:
            return store.start_bot_usage_turn(value)
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @app.post(
        "/internal/v1/usage/turns/{audit_turn_id}/messages",
        dependencies=[Depends(service_access)],
    )
    def append_usage_message(
        audit_turn_id: str, value: BotUsageMessageCreate
    ) -> dict[str, object]:
        try:
            return store.append_bot_usage_message(audit_turn_id, value)
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @app.post(
        "/internal/v1/usage/turns/{audit_turn_id}/runtime",
        dependencies=[Depends(service_access)],
    )
    def update_usage_runtime(
        audit_turn_id: str, value: BotUsageRuntimeUpdate
    ) -> dict[str, object]:
        try:
            return store.update_bot_usage_runtime(audit_turn_id, value)
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @app.post(
        "/internal/v1/usage/turns/{audit_turn_id}/complete",
        dependencies=[Depends(service_access)],
    )
    def complete_usage_turn(
        audit_turn_id: str, value: BotUsageTurnComplete
    ) -> dict[str, object]:
        try:
            return store.complete_bot_usage_turn(audit_turn_id, value)
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @app.post(
        "/internal/v1/usage/turns/{audit_turn_id}/events",
        dependencies=[Depends(service_access)],
    )
    def append_runtime_events(audit_turn_id: str, value: BotRuntimeEvents) -> dict[str, object]:
        try:
            return store.append_bot_runtime_events(audit_turn_id, value)
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    def record_tool_usage(
        *,
        access: AccessGrant,
        tool_name: str,
        arguments: dict[str, object],
        audit_turn_id: str | None,
        tool_call_id: str | None,
        started_at: datetime,
        started_clock: float,
        response: object | None = None,
        rows_returned: int | None = None,
        error: Exception | None = None,
    ) -> None:
        try:
            response_bytes = (
                sum(len(part.encode("utf-8")) for part in json.JSONEncoder(
                    ensure_ascii=False, allow_nan=False, separators=(",", ":"),
                    default=jsonable_encoder).iterencode(response))
                if response is not None else None
            )
            store.record_bot_tool_call(
                tool_call_id=tool_call_id or "tool-" + uuid.uuid4().hex,
                audit_turn_id=audit_turn_id,
                principal_id=access.principal_id,
                tool_name=tool_name,
                arguments=arguments,
                succeeded=error is None,
                rows_returned=rows_returned,
                response_bytes=response_bytes,
                response=response,
                has_more=(
                    bool(response.get("has_more"))
                    if isinstance(response, dict) else False
                ),
                next_cursor=(
                    str(response.get("next_cursor"))
                    if isinstance(response, dict) and response.get("next_cursor")
                    else None
                ),
                was_truncated=False,
                duration_ms=round((time.perf_counter() - started_clock) * 1000),
                error_code=(type(error).__name__ if error is not None else None),
                error_text=(str(error)[:2_000] if error is not None else None),
                started_at=started_at,
            )
        except Exception:
            # Auditing is deliberately fail-open: a telemetry outage must not
            # prevent an authorized operational answer.
            LOGGER.exception("Unable to record Customer360 tool usage")

    from .jev_routes import register as register_jev
    register_jev(app, store, retrieval_access, configured.jev_api_key, audit=record_tool_usage)

    @app.post("/v2/query")
    def query(
        value: QueryRequest,
        access: AccessGrant = Depends(retrieval_access),
        audit_turn_id: str | None = Header(default=None, alias="X-Customer360-Audit-Turn-ID"),
        tool_call_id: str | None = Header(default=None, alias="X-Customer360-Tool-Call-ID"),
    ) -> dict[str, object]:
        started_at = datetime.now(timezone.utc)
        started_clock = time.perf_counter()
        arguments = value.model_dump(mode="json")
        try:
            page = store.execute_query(value, access)
            result = {
                "schema_version": "2.0",
                "entity": value.entity,
                "returned_count": len(page.rows),
                "has_more": page.has_more,
                "next_cursor": page.next_cursor,
                "snapshot": page.snapshot,
                "next_request": (
                    {**value.model_dump(mode="json", exclude_none=True), "cursor": page.next_cursor}
                    if page.has_more and page.next_cursor else None
                ),
                "rows": list(page.rows),
            }
        except Exception as error:
            record_tool_usage(
                access=access, tool_name="customer360_query", arguments=arguments,
                audit_turn_id=audit_turn_id, tool_call_id=tool_call_id,
                started_at=started_at, started_clock=started_clock, error=error,
            )
            if isinstance(error, PermissionError):
                raise HTTPException(status_code=403, detail=str(error)) from error
            if isinstance(error, QueryContractError):
                raise HTTPException(status_code=400, detail=str(error)) from error
            raise
        record_tool_usage(
            access=access, tool_name="customer360_query", arguments=arguments,
            audit_turn_id=audit_turn_id, tool_call_id=tool_call_id,
            started_at=started_at, started_clock=started_clock, response=result,
            rows_returned=len(page.rows),
        )
        return result

    @app.get("/v2/catalog")
    def data_catalog(access: AccessGrant = Depends(retrieval_access)) -> dict[str, object]:
        from .catalog import CORE_FIELDS, describe_catalog
        access.require("analytics.query")
        entities = []
        for entity in CORE_FIELDS:
            try:
                access.require(f"{entity}.read")
            except PermissionError:
                continue
            entities.append(entity)
        result = describe_catalog(store.catalog(), entities)
        return result

    @app.post("/v2/customers/get")
    def customers_get(
        value: CustomersGetRequest,
        access: AccessGrant = Depends(retrieval_access),
        audit_turn_id: str | None = Header(default=None, alias="X-Customer360-Audit-Turn-ID"),
        tool_call_id: str | None = Header(default=None, alias="X-Customer360-Tool-Call-ID"),
    ) -> dict[str, object]:
        started_at = datetime.now(timezone.utc)
        started_clock = time.perf_counter()
        arguments = value.model_dump(mode="json")
        try:
            result = store.customers_get(value.customer_ids, access)
        except Exception as error:
            record_tool_usage(
                access=access, tool_name="customer360_customers_get", arguments=arguments,
                audit_turn_id=audit_turn_id, tool_call_id=tool_call_id,
                started_at=started_at, started_clock=started_clock, error=error,
            )
            if isinstance(error, PermissionError):
                raise HTTPException(status_code=403, detail=str(error)) from error
            raise
        record_tool_usage(
            access=access, tool_name="customer360_customers_get", arguments=arguments,
            audit_turn_id=audit_turn_id, tool_call_id=tool_call_id,
            started_at=started_at, started_clock=started_clock, response=result,
            rows_returned=len(result["customers"]),
        )
        return result

    @app.post("/v2/calls/get")
    def calls_get(
        value: CallsGetRequest,
        access: AccessGrant = Depends(retrieval_access),
        audit_turn_id: str | None = Header(default=None, alias="X-Customer360-Audit-Turn-ID"),
        tool_call_id: str | None = Header(default=None, alias="X-Customer360-Tool-Call-ID"),
    ) -> dict[str, object]:
        started_at = datetime.now(timezone.utc)
        started_clock = time.perf_counter()
        arguments = value.model_dump(mode="json")
        try:
            result = store.calls_get(value.call_ids, value.include, access)
        except Exception as error:
            record_tool_usage(
                access=access, tool_name="customer360_calls_get", arguments=arguments,
                audit_turn_id=audit_turn_id, tool_call_id=tool_call_id,
                started_at=started_at, started_clock=started_clock, error=error,
            )
            if isinstance(error, PermissionError):
                raise HTTPException(status_code=403, detail=str(error)) from error
            raise
        record_tool_usage(
            access=access, tool_name="customer360_calls_get", arguments=arguments,
            audit_turn_id=audit_turn_id, tool_call_id=tool_call_id,
            started_at=started_at, started_clock=started_clock, response=result,
            rows_returned=len(result["calls"]),
        )
        return result

    @app.post("/v2/memory/get")
    def memory_get(
        value: MemoryGetRequest,
        access: AccessGrant = Depends(retrieval_access),
        audit_turn_id: str | None = Header(default=None, alias="X-Customer360-Audit-Turn-ID"),
        tool_call_id: str | None = Header(default=None, alias="X-Customer360-Tool-Call-ID"),
    ) -> dict[str, object]:
        started_at = datetime.now(timezone.utc)
        started_clock = time.perf_counter()
        arguments = value.model_dump(mode="json")
        try:
            result = store.memory_get(value, access)
        except Exception as error:
            record_tool_usage(
                access=access, tool_name="customer360_memory_get", arguments=arguments,
                audit_turn_id=audit_turn_id, tool_call_id=tool_call_id,
                started_at=started_at, started_clock=started_clock, error=error,
            )
            if isinstance(error, PermissionError):
                raise HTTPException(status_code=403, detail=str(error)) from error
            raise
        record_tool_usage(
            access=access, tool_name="customer360_memory_get", arguments=arguments,
            audit_turn_id=audit_turn_id, tool_call_id=tool_call_id,
            started_at=started_at, started_clock=started_clock, response=result,
            rows_returned=len(result["documents"]),
        )
        return result

    @app.post("/v2/memory/put")
    def memory_put(
        value: MemoryPutRequest,
        access: AccessGrant = Depends(retrieval_access),
        audit_turn_id: str | None = Header(default=None, alias="X-Customer360-Audit-Turn-ID"),
        tool_call_id: str | None = Header(default=None, alias="X-Customer360-Tool-Call-ID"),
    ) -> dict[str, object]:
        started_at = datetime.now(timezone.utc)
        started_clock = time.perf_counter()
        arguments = value.model_dump(mode="json")
        try:
            result = store.memory_put(value, access)
        except Exception as error:
            record_tool_usage(
                access=access, tool_name="customer360_memory_put", arguments=arguments,
                audit_turn_id=audit_turn_id, tool_call_id=tool_call_id,
                started_at=started_at, started_clock=started_clock, error=error,
            )
            if isinstance(error, PermissionError):
                raise HTTPException(status_code=403, detail=str(error)) from error
            if isinstance(error, ValueError):
                raise HTTPException(status_code=409, detail=str(error)) from error
            raise
        record_tool_usage(
            access=access, tool_name="customer360_memory_put", arguments=arguments,
            audit_turn_id=audit_turn_id, tool_call_id=tool_call_id,
            started_at=started_at, started_clock=started_clock, response=result,
            rows_returned=len(result["documents"]),
        )
        return result

    def task_session_access(authorization: str | None) -> tuple[str, AccessGrant]:
        token = _bearer_token(authorization)
        try:
            access = store.access_for_session(token)
        except PermissionError as error:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail=str(error),
            ) from error
        return token, access

    @app.post("/v2/automation/run-state")
    def automation_run_state(
        value: RunStateRequest,
        authorization: str | None = Header(default=None),
        audit_turn_id: str | None = Header(default=None, alias="X-Customer360-Audit-Turn-ID"),
        tool_call_id: str | None = Header(default=None, alias="X-Customer360-Tool-Call-ID"),
    ) -> dict[str, object]:
        from .automation_store import AutomationStore

        token, access = task_session_access(authorization)
        started_at = datetime.now(timezone.utc)
        started_clock = time.perf_counter()
        arguments = value.model_dump(mode="json")
        try:
            result = AutomationStore(store).run_state(_token_hash(token), value)
        except Exception as error:
            record_tool_usage(
                access=access, tool_name="run_state", arguments=arguments,
                audit_turn_id=audit_turn_id, tool_call_id=tool_call_id,
                started_at=started_at, started_clock=started_clock, error=error,
            )
            if isinstance(error, PermissionError):
                raise HTTPException(status_code=403, detail=str(error)) from error
            if isinstance(error, ValueError):
                raise HTTPException(status_code=400, detail=str(error)) from error
            raise
        record_tool_usage(
            access=access, tool_name="run_state", arguments=arguments,
            audit_turn_id=audit_turn_id, tool_call_id=tool_call_id,
            started_at=started_at, started_clock=started_clock, response=result,
        )
        return result

    @app.post("/v2/automation/deliver")
    def automation_deliver(
        authorization: str | None = Header(default=None),
        audit_turn_id: str | None = Header(default=None, alias="X-Customer360-Audit-Turn-ID"),
        tool_call_id: str | None = Header(default=None, alias="X-Customer360-Tool-Call-ID"),
    ) -> dict[str, object]:
        from .automation_store import AutomationStore

        token, access = task_session_access(authorization)
        started_at = datetime.now(timezone.utc)
        started_clock = time.perf_counter()
        try:
            result = AutomationStore(store).task_delivery(_token_hash(token))
        except Exception as error:
            record_tool_usage(
                access=access, tool_name="deliver", arguments={},
                audit_turn_id=audit_turn_id, tool_call_id=tool_call_id,
                started_at=started_at, started_clock=started_clock, error=error,
            )
            if isinstance(error, PermissionError):
                raise HTTPException(status_code=403, detail=str(error)) from error
            raise
        record_tool_usage(
            access=access, tool_name="deliver", arguments={},
            audit_turn_id=audit_turn_id, tool_call_id=tool_call_id,
            started_at=started_at, started_clock=started_clock, response=result,
        )
        return result

    return app


def _bearer_token(value: str | None) -> str:
    prefix = "Bearer "
    if not value or not value.startswith(prefix):
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Bearer authentication is required.",
        )
    token = value[len(prefix):].strip()
    if not token:
        raise HTTPException(
            status_code=status.HTTP_401_UNAUTHORIZED,
            detail="Bearer authentication is required.",
        )
    return token

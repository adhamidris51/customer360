from __future__ import annotations

import base64
import hashlib
import hmac
import json
import time
from typing import Any

from fastapi import FastAPI, HTTPException, Query, Request, Response, status
from fastapi.responses import HTMLResponse

from .config import IntelligenceServiceSettings
from .dingtalk_sso import DingTalkSsoClient, DingTalkSsoError
from .usage_ui import USAGE_CSS, USAGE_SCRIPT, render_usage_markdown
from .guidance_ui import GUIDANCE_CSS, GUIDANCE_SCRIPT
from .automation_ui import AUTOMATION_CSS, AUTOMATION_SCRIPT
from .codex_status_ui import CODEX_STATUS_SCRIPT
from .dws_ui import DWS_SCRIPT
from .dws_routes import dws_available
from .access_enrollment_ui import ENROLLMENT_SCRIPT
from .dingtalk_picker_ui import DINGTALK_PICKER_SCRIPT
from .access_enrollment import DingTalkPickerConfig, register_enrollment
from .models import (
    AccessRequestDecision,
    AccessRequestCreate,
    AccessUiCrmHandler,
    AccessUiDecision,
    AccessUiRequest,
    DingTalkAuthCode,
    DingTalkIdentity,
    RuntimeAssetPublish,
    RuntimeAssetRevisionCreate,
)


_COOKIE_NAME = "customer360_access_identity"


def register_access_ui(
    app: FastAPI,
    settings: IntelligenceServiceSettings,
    store: Any,
    *,
    dingtalk_sso_client: object | None = None,
) -> None:
    """Register DingTalk access onboarding and its isolated local test mode."""

    sso_client = dingtalk_sso_client
    if sso_client is None and settings.dingtalk_sso_enabled:
        sso_client = DingTalkSsoClient(
            corp_id=str(settings.dingtalk_corp_id),
            app_key=str(settings.dingtalk_app_key),
            app_secret=str(settings.dingtalk_app_secret),
        )

    def require_test_mode() -> None:
        if not settings.access_ui_test_mode:
            raise HTTPException(status_code=404, detail="Not found.")

    def require_access_ui() -> None:
        if not (
            settings.access_ui_test_mode or settings.dingtalk_sso_enabled
        ):
            raise HTTPException(status_code=404, detail="Not found.")

    def browser_identity(request: Request) -> DingTalkIdentity:
        require_access_ui()
        token = request.cookies.get(_COOKIE_NAME, "")
        try:
            return decode_test_identity(token, settings.service_token)
        except ValueError as error:
            raise HTTPException(
                status_code=status.HTTP_401_UNAUTHORIZED,
                detail="DingTalk authentication is required.",
            ) from error

    def resolve(identity: DingTalkIdentity) -> dict[str, object]:
        return store.resolve_dingtalk_access(
            identity, settings.session_ttl_seconds
        )

    register_enrollment(app, store, browser_identity, resolve, sso_client)

    from .automation_routes import register_portal
    register_portal(app, store, browser_identity, resolve)
    from .dws_routes import register_dws_portal
    register_dws_portal(app, store, browser_identity, resolve)

    @app.get('/access/api/codex-status', include_in_schema=False)
    def codex_status(request: Request):
        from .codex_status import read_status
        actor = _active_principal(resolve(browser_identity(request)))
        try:
            store.principal_access(actor).require('access.manage')
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        return read_status(store)

    @app.post('/access/api/dingtalk-picker-config')
    def dingtalk_picker_config(request: Request, value: DingTalkPickerConfig):
        from urllib.parse import urlsplit
        identity=browser_identity(request)
        resolved=resolve(identity)
        try:
            store.principal_access(resolved.get('principal_id','')).require('access.manage')
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        url=value.url;parsed=urlsplit(url)
        if parsed.scheme not in {'http','https'} or parsed.netloc!=request.headers.get('host') or parsed.fragment or parsed.username:
            raise HTTPException(400,'JSAPI signing is restricted to this portal origin.')
        if sso_client is None or identity.corp_id != sso_client.corp_id:raise HTTPException(503,'DingTalk SSO is unavailable for this organization.')
        try:return sso_client.jsapi_config(url)
        except DingTalkSsoError as error:raise HTTPException(502,str(error)) from error

    @app.get("/access", response_class=HTMLResponse, include_in_schema=False)
    def access_page() -> HTMLResponse:
        require_access_ui()
        config = json.dumps(
            {
                "ssoEnabled": settings.dingtalk_sso_enabled,
                "testMode": settings.access_ui_test_mode,
                "dwsEnabled": dws_available(),
                "corpId": settings.dingtalk_corp_id or "",
            },
            ensure_ascii=False,
            separators=(",", ":"),
        ).replace("<", "\\u003c")
        return HTMLResponse(_ACCESS_HTML.replace("__ACCESS_CONFIG__", config)
                            .replace("__USAGE_SCRIPT__", USAGE_SCRIPT)
                            .replace("__USAGE_CSS__", USAGE_CSS + GUIDANCE_CSS + AUTOMATION_CSS)
                            .replace("__GUIDANCE_SCRIPT__", GUIDANCE_SCRIPT + AUTOMATION_SCRIPT + CODEX_STATUS_SCRIPT + DWS_SCRIPT + DINGTALK_PICKER_SCRIPT + ENROLLMENT_SCRIPT),
                            headers={"Cache-Control": "no-store"})

    @app.post(
        "/access/api/dingtalk-session", include_in_schema=False
    )
    def create_dingtalk_session(
        value: DingTalkAuthCode, response: Response
    ) -> dict[str, str]:
        if not settings.dingtalk_sso_enabled or sso_client is None:
            raise HTTPException(status_code=404, detail="Not found.")
        try:
            identity = sso_client.exchange_code(value.code)
        except DingTalkSsoError as error:
            raise HTTPException(status_code=401, detail=str(error)) from error
        token = encode_test_identity(
            identity,
            settings.service_token,
            settings.access_ui_session_ttl_seconds,
        )
        response.set_cookie(
            _COOKIE_NAME,
            token,
            max_age=settings.access_ui_session_ttl_seconds,
            httponly=True,
            secure=True,
            samesite="lax",
            path="/access",
        )
        return {"status": "ready"}

    @app.post("/access/api/test-session", include_in_schema=False)
    def create_test_session(value: DingTalkIdentity, response: Response):
        require_test_mode()
        token = encode_test_identity(
            value,
            settings.service_token,
            settings.access_ui_session_ttl_seconds,
        )
        response.set_cookie(
            _COOKIE_NAME,
            token,
            max_age=settings.access_ui_session_ttl_seconds,
            httponly=True,
            secure=False,
            samesite="strict",
            path="/access",
        )
        return {"status": "ready"}

    @app.delete("/access/api/session", include_in_schema=False)
    def delete_session(response: Response):
        require_access_ui()
        response.delete_cookie(_COOKIE_NAME, path="/access")
        return {"status": "signed_out"}

    @app.delete("/access/api/test-session", include_in_schema=False)
    def delete_test_session(response: Response):
        require_test_mode()
        response.delete_cookie(_COOKIE_NAME, path="/access")
        return {"status": "signed_out"}

    @app.get("/access/api/me", include_in_schema=False)
    def access_me(request: Request) -> dict[str, object]:
        identity = browser_identity(request)
        result = dict(resolve(identity))
        result.pop("retrieval_token", None)
        result.pop("retrieval_expires_at", None)
        result["identity"] = identity.model_dump()
        if result.get("status") == "active":
            result["permissions"] = sorted(store.principal_access(result["principal_id"]).permissions)
        return result

    @app.post("/access/api/request", include_in_schema=False)
    def request_access(
        value: AccessUiRequest, request: Request
    ) -> dict[str, object]:
        identity = browser_identity(request)
        try:
            return store.create_access_request(
                AccessRequestCreate(
                    **identity.model_dump(), **value.model_dump()
                )
            )
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @app.post("/access/api/crm-handler/validate", include_in_schema=False)
    def validate_crm_handler(
        value: AccessUiCrmHandler, request: Request
    ) -> dict[str, object]:
        browser_identity(request)
        try:
            result = store.validate_crm_handler(value.crm_username)
        except ValueError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        return {
            "status": result["status"],
            "crm_username": result["crm_username"],
        }

    @app.get("/access/api/crm-handlers", include_in_schema=False)
    def crm_handlers(
        request: Request,
        q: str = Query(default="", max_length=255),
    ) -> dict[str, object]:
        browser_identity(request)
        return {"handlers": store.search_crm_handlers(q, limit=30)}

    @app.get("/access/api/requests", include_in_schema=False)
    def pending_access_requests(request: Request) -> dict[str, object]:
        identity = browser_identity(request)
        actor = _active_principal(resolve(identity))
        try:
            rows = store.list_access_requests(
                actor_principal_id=actor, request_status="pending"
            )
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        return {"count": len(rows), "requests": rows}

    @app.get("/access/api/options", include_in_schema=False)
    def access_options(request: Request) -> dict[str, object]:
        identity = browser_identity(request)
        actor = _active_principal(resolve(identity))
        try:
            return store.access_options(actor_principal_id=actor)
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error

    @app.get("/access/api/usage/overview", include_in_schema=False)
    def usage_overview(
        request: Request,
        days: int = Query(default=7, ge=1, le=365),
        period: str = Query(default="days", pattern="^(days|ytd|all)$"),
    ) -> dict[str, object]:
        identity = browser_identity(request)
        actor = _active_principal(resolve(identity))
        try:
            return store.bot_usage_overview(
                actor_principal_id=actor, days=days, period=period
            )
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @app.get("/access/api/usage/sessions", include_in_schema=False)
    def usage_sessions(request: Request, q: str = Query(default="", max_length=500),
                       turn_status: str = Query(default="", max_length=64),
                       limit: int = Query(default=50, ge=1, le=200),
                       offset: int = Query(default=0, ge=0, le=1_000_000)):
        actor = _active_principal(resolve(browser_identity(request)))
        try:
            rows = store.list_bot_usage_sessions(actor_principal_id=actor, query=q,
                turn_status=turn_status, limit=limit, offset=offset)
            return {"sessions": rows, "count": len(rows), "offset": offset}
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error

    @app.get("/access/api/usage/sessions/{audit_turn_id}", include_in_schema=False)
    def usage_session_detail(audit_turn_id: str, request: Request, include_content: bool = True):
        actor = _active_principal(resolve(browser_identity(request)))
        try:
            return store.bot_usage_session_detail(actor_principal_id=actor,
                                                  audit_turn_id=audit_turn_id, include_content=include_content)
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @app.get("/access/api/usage/turns", include_in_schema=False)
    def usage_turns(
        request: Request,
        q: str = Query(default="", max_length=500),
        turn_status: str = Query(default="", max_length=64),
        limit: int = Query(default=50, ge=1, le=200),
        offset: int = Query(default=0, ge=0, le=1_000_000),
    ) -> dict[str, object]:
        identity = browser_identity(request)
        actor = _active_principal(resolve(identity))
        try:
            rows = store.list_bot_usage_turns(
                actor_principal_id=actor,
                query=q,
                turn_status=turn_status,
                limit=limit,
                offset=offset,
            )
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error
        return {"count": len(rows), "offset": offset, "turns": rows}

    @app.get(
        "/access/api/usage/turns/{audit_turn_id}", include_in_schema=False
    )
    def usage_turn_detail(
        audit_turn_id: str, request: Request, include_trace: bool = True
    ) -> dict[str, object]:
        identity = browser_identity(request)
        actor = _active_principal(resolve(identity))
        try:
            data = store.bot_usage_turn_detail(
                actor_principal_id=actor, audit_turn_id=audit_turn_id, include_trace=include_trace,
                include_bodies=False,
            )
            data["turn"]["response_html"] = render_usage_markdown(data["turn"].get("response_text") or "")
            return data
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @app.get("/access/api/usage/tools/{tool_call_id}/evidence", include_in_schema=False)
    def tool_evidence(tool_call_id: str, request: Request):
        identity = browser_identity(request)
        actor = _active_principal(resolve(identity))
        try:
            store.bot_tool_evidence(actor_principal_id=actor, tool_call_id=tool_call_id)
            raise HTTPException(410, "Full tool-response audit retention is disabled. Operation metadata and run reports remain available.")
        except PermissionError as error:
            raise HTTPException(403,str(error)) from error
        except (KeyError,FileNotFoundError) as error:
            raise HTTPException(404,str(error)) from error

    @app.get("/access/api/runtime-assets", include_in_schema=False)
    def runtime_assets(request: Request) -> dict[str, object]:
        identity = browser_identity(request)
        actor = _active_principal(resolve(identity))
        try:
            assets = store.list_runtime_assets(actor_principal_id=actor)
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        return {"count": len(assets), "assets": assets}

    @app.get("/access/api/runtime-assets/{asset_id}/history", include_in_schema=False)
    def runtime_asset_history(asset_id: str, request: Request) -> dict[str, object]:
        actor = _active_principal(resolve(browser_identity(request)))
        try:
            return {"changes": store.runtime_asset_history(asset_id, actor_principal_id=actor)}
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error

    @app.put(
        "/access/api/runtime-assets/{asset_id}/revisions",
        include_in_schema=False,
    )
    def save_runtime_asset_revision(
        asset_id: str,
        value: RuntimeAssetRevisionCreate,
        request: Request,
    ) -> dict[str, object]:
        identity = browser_identity(request)
        actor = _active_principal(resolve(identity))
        try:
            return store.save_runtime_asset_revision(
                asset_id, value, actor_principal_id=actor
            )
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=400, detail=str(error)) from error

    @app.post(
        "/access/api/runtime-assets/{asset_id}/publish",
        include_in_schema=False,
    )
    def publish_runtime_asset(
        asset_id: str,
        value: RuntimeAssetPublish,
        request: Request,
    ) -> dict[str, object]:
        identity = browser_identity(request)
        actor = _active_principal(resolve(identity))
        try:
            return store.publish_runtime_asset(
                asset_id, value, actor_principal_id=actor
            )
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error

    @app.post(
        "/access/api/requests/{request_id}/decision", include_in_schema=False
    )
    def decide_request(
        request_id: str, value: AccessUiDecision, request: Request
    ) -> dict[str, object]:
        identity = browser_identity(request)
        actor = _active_principal(resolve(identity))
        try:
            return store.decide_access_request(
                request_id,
                AccessRequestDecision(
                    actor_principal_id=actor,
                    decision=value.decision,
                    note=value.note,
                    approved_role=value.approved_role,
                    scope_kind=value.scope_kind,
                    team_names=value.team_names,
                ),
            )
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        except KeyError as error:
            raise HTTPException(status_code=404, detail=str(error)) from error
        except ValueError as error:
            raise HTTPException(status_code=409, detail=str(error)) from error

    @app.get(
        "/access/api/customer/{record_id}", include_in_schema=False
    )
    def test_customer_access(
        record_id: str, request: Request
    ) -> dict[str, object]:
        identity = browser_identity(request)
        resolved = resolve(identity)
        _active_principal(resolved)
        token = str(resolved.get("retrieval_token") or "")
        try:
            access = store.access_for_session(token)
        except PermissionError as error:
            raise HTTPException(status_code=401, detail=str(error)) from error
        context = store.customers_get([record_id], access)
        customers = context.get("customers") or []
        if not customers:
            raise HTTPException(status_code=404, detail="Customer not found.")
        customer = customers[0].get("customer") or {}
        return {
            "status": "authorized",
            "record_id": record_id,
            "display_name": customer.get("display_name"),
            "primary_owner": customer.get("primary_owner"),
            "secondary_owner": customer.get("secondary_owner"),
        }


def encode_test_identity(
    identity: DingTalkIdentity, secret: str, ttl_seconds: int
) -> str:
    payload = {
        **identity.model_dump(),
        "exp": int(time.time()) + int(ttl_seconds),
    }
    raw = json.dumps(
        payload, ensure_ascii=False, separators=(",", ":"), sort_keys=True
    ).encode("utf-8")
    body = base64.urlsafe_b64encode(raw).rstrip(b"=")
    signature = hmac.new(secret.encode("utf-8"), body, hashlib.sha256).digest()
    return body.decode("ascii") + "." + _b64(signature)


def decode_test_identity(token: str, secret: str) -> DingTalkIdentity:
    body_text, separator, signature_text = str(token).partition(".")
    if not separator:
        raise ValueError("Invalid test identity session.")
    try:
        body = body_text.encode("ascii")
        supplied = _unb64(signature_text)
        expected = hmac.new(
            secret.encode("utf-8"), body, hashlib.sha256
        ).digest()
        if not hmac.compare_digest(expected, supplied):
            raise ValueError("Invalid test identity signature.")
        payload = json.loads(_unb64(body_text).decode("utf-8"))
    except (UnicodeError, ValueError, json.JSONDecodeError) as error:
        raise ValueError("Invalid test identity session.") from error
    if int(payload.pop("exp", 0)) <= int(time.time()):
        raise ValueError("Test identity session expired.")
    return DingTalkIdentity.model_validate(payload)


def _active_principal(result: dict[str, object]) -> str:
    if result.get("status") != "active" or not result.get("principal_id"):
        raise HTTPException(status_code=403, detail="Active access is required.")
    return str(result["principal_id"])


def _b64(value: bytes) -> str:
    return base64.urlsafe_b64encode(value).rstrip(b"=").decode("ascii")


def _unb64(value: str) -> bytes:
    encoded = value.encode("ascii")
    return base64.urlsafe_b64decode(encoded + b"=" * (-len(encoded) % 4))


_ACCESS_HTML = """<!doctype html>
<html lang="en">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width,initial-scale=1">
  <title>Customer360 Access</title>
  <style>
    :root{font-family:Inter,system-ui,-apple-system,sans-serif;color:#092e52;background:#eef5f8}
    *{box-sizing:border-box}body{margin:0}.page{max-width:none;margin:32px auto;background:#fff;
    min-height:520px;border-top:6px solid #f4c400;box-shadow:0 16px 48px #11395b1c}
    header{padding:30px 34px 22px;border-bottom:1px solid #d9e6ee}.brand{font-size:12px;
    letter-spacing:.12em;color:#0675cf;font-weight:700}h1{font-size:28px;margin:8px 0 4px}h2{margin-top:8px}
    .muted{color:#607d98}main{padding:28px 34px 38px}.card{border:1px solid #cfe0eb;
    border-radius:12px;padding:22px;margin-bottom:18px}.test{background:#fff9dc;border-color:#ead476}
    label{display:block;font-size:13px;color:#52728f;margin:14px 0 6px}input,select,textarea{width:100%;
    border:1px solid #bcd2e1;border-radius:8px;padding:12px 13px;font:inherit;color:#092e52;background:#fff}
    select[multiple]{min-height:112px}textarea{min-height:82px;resize:vertical}button{border:0;border-radius:8px;
    padding:11px 18px;font:inherit;cursor:pointer;background:#0877cf;color:#fff;margin-top:16px}
    button:disabled{opacity:.45;cursor:not-allowed}button.secondary{background:#e7f0f6;color:#174768;margin-left:8px}
    button.danger{background:#fff0f1;color:#c9283e;border:1px solid #ffc4cb}.row{display:grid;
    grid-template-columns:1fr 1fr;gap:14px}.topline{display:flex;justify-content:space-between;align-items:center;gap:16px}
    .pill{display:inline-block;border-radius:999px;padding:5px 10px;background:#e9f5fc;color:#086ebc;
    font-size:12px;margin:2px}.pill.ok{background:#e5f8ef;color:#087b50}.pill.warn{background:#fff2c9;color:#8b6200}
    .request h3{margin:0 0 6px}.facts{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));
    gap:10px;margin:16px 0}.fact{background:#f5f9fc;border-radius:8px;padding:11px}.fact small{display:block;
    color:#69839a;margin-bottom:4px}.helper{font-size:13px;color:#607d98;margin-top:6px}.hidden{display:none}
    .lookup{position:relative}.suggestions{position:absolute;z-index:5;left:0;right:0;background:#fff;
    border:1px solid #bcd2e1;border-radius:8px;box-shadow:0 10px 24px #11395b20;max-height:210px;overflow:auto}
    button.suggestion{display:block;width:100%;margin:0;padding:10px 13px;border-radius:0;background:#fff;color:#092e52;text-align:left}
    button.suggestion:hover{background:#eef6fb}.checklist{max-height:180px;overflow:auto;border:1px solid #bcd2e1;border-radius:8px;padding:7px 12px}
    .checklist label{display:flex;align-items:center;gap:8px;margin:5px 0;color:#173f60}.checklist input{width:auto;margin:0}
    .multi-select{border:1px solid #bcd2e1;border-radius:8px;background:#fff}.multi-select summary{cursor:pointer;padding:12px 13px;color:#173f60}
    .multi-body{padding:0 10px 10px}.multi-body .checklist{margin-top:8px}
    .empty{text-align:center;padding:48px 10px;color:#66839a}.error{color:#bd2438;margin-top:12px}
    .success{color:#087b50;margin-top:12px}pre{white-space:pre-wrap;background:#f4f8fb;padding:14px;border-radius:8px}
    .admin-nav{display:flex;gap:8px;margin:22px 0}.admin-nav button{margin:0}.admin-nav button.inactive{background:#e7f0f6;color:#174768}
    .stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin:14px 0 20px}.stat{background:#f5f9fc;border-radius:9px;padding:14px}
    .stat strong{display:block;font-size:22px;margin-top:4px}.toolbar{display:grid;grid-template-columns:1fr 180px 110px;gap:10px;align-items:end}
    .turn{cursor:pointer}.turn:hover{border-color:#78b6df}.turn-head{display:flex;justify-content:space-between;gap:14px}.turn p{margin:10px 0 0}
    .timeline{border-left:3px solid #cfe0eb;padding-left:14px;margin:14px 0}.timeline-item{margin:12px 0}.response{max-height:420px;overflow:auto}
    @media(max-width:640px){.page{margin:0;min-height:100vh}.row,.facts{grid-template-columns:1fr}
    header,main{padding-left:20px;padding-right:20px}.stats{grid-template-columns:1fr 1fr}.toolbar{grid-template-columns:1fr}}
    __USAGE_CSS__
  </style>
</head>
<body><div class="page"><header><div class="brand">CUSTOMER360</div>
  <h1>Customer360 Access</h1><div class="muted">Request and manage access to Customer360.</div>
</header><main id="app"></main></div>
<script src="https://g.alicdn.com/dingding/dingtalk-jsapi/3.0.36/dingtalk.open.js"></script>
<script>
const accessConfig=__ACCESS_CONFIG__;
const app=document.getElementById('app');
const originalHeader=document.querySelector('header').innerHTML;
const esc=v=>String(v??'').replace(/[&<>"']/g,c=>({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
async function api(url,options={},renew=true){const generation=sessionGeneration;const r=await fetch(url,{...options,headers:{'Content-Type':'application/json',...(options.headers||{})}});
  if(r.status===401&&renew&&accessConfig.ssoEnabled&&url.startsWith('/access/api/')&&!['/access/api/dingtalk-session','/access/api/session'].includes(url)){
    if(generation===sessionGeneration)await renewDingTalkSession();return api(url,options,false);
  }
  const body=await r.json().catch(()=>({detail:'Request failed.'}));if(!r.ok){const e=new Error(body.detail||'Request failed.');e.status=r.status;throw e}return body}
function error(e,id='message'){const node=document.getElementById(id);if(node){node.className='error';node.textContent=e.message}}
function login(){const q=new URLSearchParams(location.search);app.innerHTML=`<div class="card test"><strong>Local TEST identity</strong>
  <div class="muted">Production receives these values from DingTalk automatically.</div>
  <label>Corp ID</label><input id="corp" value="${esc(q.get('corp_id')||'')}">
  <label>Staff ID</label><input id="staff" value="${esc(q.get('staff_id')||'')}">
  <label>Display name</label><input id="name" value="${esc(q.get('display_name')||'')}">
  <button onclick="setIdentity()">Continue</button><div id="message"></div></div>`}
async function setIdentity(){try{await api('/access/api/test-session',{method:'POST',body:JSON.stringify({corp_id:corp.value,staff_id:staff.value,display_name:name.value||null})});location.href='/access'}catch(e){error(e)}}
function authError(message){app.innerHTML=`<div class="card"><h2>Open in DingTalk</h2><p class="muted">Your identity is verified automatically inside DingTalk.</p>
  <button onclick="authenticate()">Try again</button><div id="message" class="error">${esc(message)}</div></div>`}
function dingTalkCode(){return new Promise((resolve,reject)=>{let settled=false;const timer=setTimeout(()=>fail({errorMessage:'DingTalk identity verification timed out. Please reopen the app.'}),12000);
  const ok=result=>{if(settled)return;settled=true;clearTimeout(timer);const code=result&&result.code;if(code)resolve(code);else reject(new Error('DingTalk returned no authorization code.'))};
  const fail=value=>{if(settled)return;settled=true;clearTimeout(timer);const raw=(value&&(value.errorMessage||value.message))||'';
    const message=/notInDingTalk|ERROR 4040/i.test(raw)?'Open this page inside DingTalk.':(raw||'Unable to verify your DingTalk identity.');reject(new Error(message))};
  const request=()=>{try{if(window.dd&&typeof window.dd.getAuthCode==='function'){Promise.resolve(window.dd.getAuthCode({corpId:accessConfig.corpId})).then(ok,fail);return}
    if(window.dd&&window.dd.runtime&&window.dd.runtime.permission){window.dd.runtime.permission.requestAuthCode({corpId:accessConfig.corpId,onSuccess:ok,onFail:fail});return}
    fail({errorMessage:'Open this page inside the DingTalk app.'})}catch(e){fail({errorMessage:e.message})}};request()})}
let authenticating=false;
let sessionRenewal=null;
let sessionGeneration=0;
function renewDingTalkSession(){
  if(!sessionRenewal)sessionRenewal=(async()=>{const code=await dingTalkCode();await api('/access/api/dingtalk-session',{method:'POST',body:JSON.stringify({code})},false);sessionGeneration++})().finally(()=>{sessionRenewal=null});
  return sessionRenewal;
}
async function authenticate(){if(authenticating)return;authenticating=true;app.innerHTML='<div class="card"><h2>Verifying DingTalk identity…</h2><p class="muted">This should only take a moment.</p></div>';
  try{await renewDingTalkSession();await start()}catch(e){authError(e.message)}finally{authenticating=false}}
async function logout(){await api('/access/api/session',{method:'DELETE'});location.href='/access'}
async function start(){try{const me=await api('/access/api/me',{},false);render(me)}catch(e){if(e.status===401){if(accessConfig.ssoEnabled){authenticate()}else if(accessConfig.testMode){login()}else{authError('Open this page inside DingTalk.')}return}authError(e.message)}}
function shell(me,body){document.querySelector('.page').classList.remove('admin-page');document.querySelector('header').innerHTML=originalHeader;app.innerHTML=`<div class="topline"><div><strong>${esc(me.identity.display_name||me.identity.staff_id)}</strong>
  <div class="muted">${esc(me.identity.staff_id)}</div></div>${me.status==='active'&&accessConfig.dwsEnabled?'<button class="secondary" data-dws-connections onclick="showDwsConnections()">My connections</button>':''}${accessConfig.testMode?'<button class="secondary" onclick="logout()">Switch test identity</button>':''}</div>${body}`}
function render(me){automationMe=me;if(me.status==='active'&&accessConfig.dwsEnabled&&new URLSearchParams(location.search).get('view')==='connections'){showDwsConnections();return}if(me.status==='active'&&me.role==='admin'){admin(me);return}
  if(me.status==='active'&&(me.permissions||[]).includes('strategies.manage')){strategyAdmin(me);return}
  if(me.status==='active'&&(me.permissions||[]).includes('automations.manage')){shell(me,`<div class="admin-nav">${automationNav(me)}</div><div id="adminContent"></div>`);adminFrame();if(!automationLink())showAutomations();return}
  if(me.status==='active'){shell(me,`<div class="card"><span class="pill ok">ACCESS READY</span><h2>${esc(me.role)}</h2>
    <p>CRM Handler: <strong>${esc(me.crm_username||'Not required for this role')}</strong></p>${me.chat_enabled===false?'<p>Reports only: you can receive authorized reports in your Customer360 conversation. Interactive chat is not enabled.</p>':''}
    <p class="muted">Your approved role and data scope are active. Continue in your private Customer360 chat.</p></div>`);return}
  if(me.status==='pending'){shell(me,`<div class="card"><span class="pill warn">PENDING REVIEW</span><h2>Request received</h2>
    <p class="muted">A Customer360 administrator will review your identity, role, department and requested scope.</p></div>`);return}
  application(me)}
function application(me){shell(me,`<div class="card"><h2>Request Customer360 access</h2>
    <p class="muted">Your DingTalk identity is already verified. Submit your correct work details for administrator review.</p>
    <div class="row"><div><label for="department">Department</label><select id="department">
      <option value="primary">Primary</option><option value="secondary">Secondary</option>
    </select></div><div><label for="requestedRole">Role</label><select id="requestedRole" onchange="roleChanged()">
      <option value="agent">Agent</option><option value="team_leader">TL</option><option value="sales_manager">Sales Manager</option>
      <option value="operations">Operations</option><option value="other">Other</option>
    </select></div></div>
    <label for="region">Region <span class="muted">(optional)</span></label><input id="region" maxlength="16">
    <div id="handlerBlock" class="lookup"><label for="crm">Agent Handler</label><input id="crm" autocomplete="off" oninput="searchHandlers()" onfocus="searchHandlers()" placeholder="Search your CRM Handler">
      <div class="helper">Required for Agents and TLs. It is validated automatically when you submit.</div><div id="handlerSuggestions" class="suggestions hidden"></div></div>
    <div id="otherBlock" class="hidden"><label for="customRole">Your role</label><input id="customRole" autocomplete="off" placeholder="Enter your role">
      <label for="reason">Reason for application <span class="muted">(optional)</span></label><textarea id="reason" placeholder="Add context only if it helps the administrator review your request."></textarea></div>
    <button id="submitButton" onclick="requestAccess()">Submit for review</button><div id="message"></div></div>`);roleChanged()}
function needsHandler(){return ['agent','team_leader'].includes(document.getElementById('requestedRole').value)}
function roleChanged(){const role=document.getElementById('requestedRole').value;document.getElementById('handlerBlock').classList.toggle('hidden',!needsHandler());
  document.getElementById('otherBlock').classList.toggle('hidden',role!=='other')}
let handlerTimer=null;
function searchHandlers(){clearTimeout(handlerTimer);const value=document.getElementById('crm').value.trim();const box=document.getElementById('handlerSuggestions');
  box.innerHTML='';box.classList.add('hidden');if(value.length<2)return;handlerTimer=setTimeout(()=>loadHandlers(value),180)}
async function loadHandlers(value){try{const data=await api('/access/api/crm-handlers?q='+encodeURIComponent(value));if(document.getElementById('crm').value.trim()!==value)return;
  const box=document.getElementById('handlerSuggestions');box.innerHTML=data.handlers.map(v=>`<button type="button" class="suggestion" data-value="${esc(v)}" onclick="selectHandler(this.dataset.value)">${esc(v)}</button>`).join('');
  box.classList.toggle('hidden',!data.handlers.length)}catch(e){error(e)}}
function selectHandler(value){document.getElementById('crm').value=value;const box=document.getElementById('handlerSuggestions');box.innerHTML='';box.classList.add('hidden')}
async function requestAccess(){const role=document.getElementById('requestedRole').value;const customRole=role==='other'?document.getElementById('customRole').value.trim():'';
  const reason=role==='other'?document.getElementById('reason').value.trim():'';const handler=needsHandler()?document.getElementById('crm').value.trim():'';
  if(needsHandler()&&!handler){error(new Error('Choose your Agent Handler.'));return}if(role==='other'&&!customRole){error(new Error('Enter your role.'));return}
  const payload={requested_role:role,department:document.getElementById('department').value,region:document.getElementById('region').value.trim()||null,
    crm_username:handler||null,custom_role:customRole||null,access_reason:reason||null};
  try{await api('/access/api/request',{method:'POST',body:JSON.stringify(payload)});start()}catch(e){error(e)}}
function adminFrame(){
  document.querySelector('.page').classList.add('admin-page');
  const connections=document.querySelector('[data-dws-connections]');
  if(connections){connections.className='inactive';document.querySelector('.admin-nav').append(connections)}
  const header=document.querySelector('header');header.innerHTML='<div class="portal-brand"><b></b><span>Customer360</span></div>';
  header.append(document.querySelector('.admin-nav'),document.querySelector('.topline'));
}
async function admin(me){shell(me,`<div class="admin-nav"><button id="accessTab" onclick="adminAccess()">Access</button>
    <button id="usageTab" class="inactive" onclick="adminUsage()">Usage & Audit</button>
    ${(me.permissions||[]).includes('strategies.manage')?'<button id="strategiesTab" class="inactive" onclick="adminStrategies()">Instructions & Skills</button>':''}<button id="codexTab" class="inactive" onclick="showCodexStatus()">Codex Status</button>${automationNav(me)}</div><div id="adminContent"></div>`);adminFrame();if(!automationLink())adminAccess()}
async function strategyAdmin(me){shell(me,`<div class="admin-nav"><button id="strategiesTab" onclick="adminStrategies()">Instructions & Skills</button>${(me.permissions||[]).includes('automations.manage')?automationNav(me):''}</div><div id="adminContent"></div>`);adminFrame();if(!automationLink())adminStrategies()}
function activateTab(name){if(name!=='codex'){clearTimeout(codexStatusTimer);codexStatusView++;}if(name!=='automations'){automationEditor++;clearTimeout(automationTimer);window.automationRunView=null;}if(name!=='strategies'&&(guidanceDirty||guidanceBusy)){if(!mayLeaveGuidance())return false;guidanceDirty=false}['access','usage','strategies','automations','codex'].forEach(x=>{const tab=document.getElementById(x+'Tab');if(tab)tab.classList.toggle('inactive',name!==x)});return true}
async function adminAccess(){if(!activateTab('access'))return;++traceLoad;++guidanceLoad;document.getElementById('adminContent').innerHTML=`<div class="card"><span class="pill ok">ACCESS ADMIN</span><button onclick="showEnrollment()" style="float:right;margin:0">Add employee</button><button class="secondary" onclick="showEmployeeAccess()">Employee permissions</button><h2>Pending access requests</h2>
    <p class="muted">Review the applicant's verified identity and requested role. Approval activates only the scope selected below.</p></div>
    <div id="requests"></div><div id="message"></div>`;
  try{const [data,options]=await Promise.all([api('/access/api/requests'),api('/access/api/options')]);const box=document.getElementById('requests');
    if(!data.count){box.innerHTML='<div class="empty">No pending requests.</div>';return}
    const roles=options.roles.filter(x=>['agent','team_leader','sales_manager','operations','other'].includes(x.role));
    box.innerHTML=data.requests.map(r=>requestCard(r,roles,options.teams)).join('');data.requests.forEach(r=>{approvalChanged(r.request_id);teamSelectionChanged(r.request_id)})
  }catch(e){error(e)}}
const fmt=n=>Number(n||0).toLocaleString();const ms=n=>n==null?'—':(Number(n)/1000).toFixed(1)+'s';
__USAGE_SCRIPT__
__GUIDANCE_SCRIPT__
function requestCard(r,roles,teams){const defaultRole=r.requested_role;
  const detected=[...(r.primary_owner_teams||[]),...(r.secondary_owner_teams||[])];
  const defaultScope=r.requested_role==='agent'?'agent':(r.requested_role==='team_leader'?'team':'');
  const roleOptions=['<option value="">Select approved role</option>',...roles.map(x=>`<option value="${esc(x.role)}" ${x.role===defaultRole?'selected':''}>${esc(x.label)}</option>`)].join('');
  const teamOptions=teams.map(t=>`<label class="team-choice-${esc(r.request_id)}" data-search="${esc(t.toLowerCase())}"><input type="checkbox" value="${esc(t)}" onchange="teamSelectionChanged('${esc(r.request_id)}')" ${detected.includes(t)?'checked':''}>${esc(t)}</label>`).join('');
  return `<div class="card request" id="card-${esc(r.request_id)}"><h3>${esc(r.display_name||r.staff_id)}</h3><div class="muted">DingTalk Staff ID: ${esc(r.staff_id)}</div>
    <div class="facts"><div class="fact"><small>Requested role</small><strong>${esc(r.custom_role||r.requested_role)}</strong></div>
    <div class="fact"><small>Department / Region</small><strong>${esc(r.department)}</strong><div class="muted">${esc(r.region||'Region not provided')}</div></div>
    <div class="fact"><small>CRM Handler</small><strong>${esc(r.crm_username||'Not required')}</strong></div>
    <div class="fact"><small>Current ownership</small><strong>Primary ${esc(r.primary_owner)} · Secondary ${esc(r.secondary_owner)}</strong><div class="muted">${esc(detected.join(', ')||'—')}</div></div></div>
    ${r.access_reason?`<div class="fact"><small>Reason / notes</small>${esc(r.access_reason)}</div>`:''}
    <div class="row"><div><label>Approved role</label><select id="role-${esc(r.request_id)}" onchange="approvalChanged('${esc(r.request_id)}')">${roleOptions}</select></div>
    <div><label>Access scope</label><select id="scope-${esc(r.request_id)}" onchange="approvalChanged('${esc(r.request_id)}')">
      <option value="" ${defaultScope===''?'selected':''}>Choose exposure</option><option value="agent" ${defaultScope==='agent'?'selected':''}>Own Portfolio</option>
      <option value="team" ${defaultScope==='team'?'selected':''}>Selected Teams</option><option value="all">All Customers</option></select></div></div>
    <div id="teams-${esc(r.request_id)}"><label for="teamSearch-${esc(r.request_id)}">Teams</label>
      <details class="multi-select" id="teamDropdown-${esc(r.request_id)}"><summary id="teamSummary-${esc(r.request_id)}">Choose teams</summary><div class="multi-body">
        <input id="teamSearch-${esc(r.request_id)}" autocomplete="off" oninput="filterTeams('${esc(r.request_id)}')" placeholder="Search teams">
        <div class="checklist" id="teamList-${esc(r.request_id)}">${teamOptions}</div></div></details><div class="helper">Choose one or more teams.</div></div>
    <label>Decision note <span class="muted">(optional)</span></label><input id="note-${esc(r.request_id)}">
    <button onclick="decide('${esc(r.request_id)}','approve')">Approve and notify</button><button class="danger" onclick="decide('${esc(r.request_id)}','reject')">Reject</button>
    <div id="message-${esc(r.request_id)}"></div></div>`}
function approvalChanged(id){const scope=document.getElementById('scope-'+id);document.getElementById('teams-'+id).classList.toggle('hidden',scope.value!=='team')}
function filterTeams(id){const value=document.getElementById('teamSearch-'+id).value.trim().toLowerCase();
  document.querySelectorAll('.team-choice-'+id).forEach(node=>node.classList.toggle('hidden',!node.dataset.search.includes(value)))}
function teamSelectionChanged(id){const count=document.querySelectorAll('#teamList-'+id+' input:checked').length;
  document.getElementById('teamSummary-'+id).textContent=count?count+' team'+(count===1?'':'s')+' selected':'Choose teams'}
async function decide(id,decision){try{const role=document.getElementById('role-'+id).value;const scope=document.getElementById('scope-'+id).value;
  const teams=[...document.querySelectorAll('#teamList-'+id+' input:checked')].map(x=>x.value);const note=document.getElementById('note-'+id).value.trim()||null;
  if(decision==='approve'&&!role)throw new Error('Choose the approved role first.');if(decision==='approve'&&!scope)throw new Error('Choose the access exposure first.');
  if(decision==='approve'&&scope==='team'&&!teams.length)throw new Error('Select at least one team.');
  await api('/access/api/requests/'+encodeURIComponent(id)+'/decision',{method:'POST',body:JSON.stringify({decision,note,approved_role:decision==='approve'?role:null,
    scope_kind:decision==='approve'?scope:null,team_names:decision==='approve'?teams:[]})});start()}catch(e){error(e,'message-'+id)}}
start();
</script></body></html>"""

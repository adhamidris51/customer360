"""Optional, retrieval-token-authorized Jev endpoints on the existing API."""
import asyncio
import logging
import time
from datetime import datetime, timezone

from fastapi import Depends, Header, HTTPException

from .jev import JevService, authorized
from .jev_contract import EvaluateRequest, tool_contract


def register(app, store, retrieval_access, key, *, audit=None):
    service = JevService(store, key) if key else None
    app.state.jev = service

    @app.get("/v2/jev/tool-contract")
    def contract(access=Depends(retrieval_access)):
        try:
            authorized(access)
        except PermissionError:
            return {"tools": []}
        return {"tools": [tool_contract()] if service else []}

    @app.post("/v2/jev/evaluate")
    def evaluate(value: EvaluateRequest, access=Depends(retrieval_access),
                 authorization: str = Header(),
                 audit_turn_id: str | None = Header(default=None, alias="X-Customer360-Audit-Turn-ID"),
                 tool_call_id: str | None = Header(default=None, alias="X-Customer360-Tool-Call-ID")):
        try:
            authorized(access)
        except PermissionError as error:
            raise HTTPException(status_code=403, detail=str(error)) from error
        if service is None:
            raise HTTPException(status_code=503, detail="Jev is not configured.")
        # Refresh each queued item, including cache hits. Actor IDs supplied by the
        # model never select permissions; automation sessions retain their restrictions.
        token = authorization.split(" ", 1)[1]
        started_at, started_clock = datetime.now(timezone.utc), time.perf_counter()
        result = service.evaluate(value, access, lambda: store.access_for_session(token))
        if audit:
            audit(access=access, tool_name="jev_evaluate", audit_turn_id=audit_turn_id,
                  tool_call_id=tool_call_id, started_at=started_at, started_clock=started_clock,
                  arguments={"item_count": len(value.items), "question_version": value.question_version},
                  response={"complete": result["complete"], "items": [
                      {k: row[k] for k in ("id", "status", "cache_hit", "new_provider_request", "usage", "estimated_cost_usd") if k in row}
                      for row in result["items"]]}, rows_returned=len(result["items"]))
        return result


async def maintenance(service):
    while True:
        try:
            await asyncio.to_thread(service.purge)
        except Exception:
            logging.getLogger(__name__).exception("Jev cache expiry failed")
        await asyncio.sleep(3600)

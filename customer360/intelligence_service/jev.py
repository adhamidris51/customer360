"""On-demand TypeSafe evaluation with authorized sources and a compact expiring cache."""
from __future__ import annotations

import hashlib
import json
import logging
import math
import random
import re
import time
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
from http import HTTPStatus
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen
from uuid import uuid4

from fastapi.encoders import jsonable_encoder

from .database import _customer_access_clause
from .jev_contract import MODEL, CustomerSource, TextSource
from .models import QueryRequest
from .query_stream import scope_key

LOGGER = logging.getLogger(__name__)
RETRYABLE_HTTP = {429, 500, 502, 503, 504, 529}
PROVIDER_BUDGET_SECONDS = 45


def retry_delay(headers, attempt):
    """Respect provider backoff, including HTTP dates and millisecond headers."""
    delays = []
    for name, scale in (("Retry-After", 1), ("retry-after-ms", .001)):
        value = headers.get(name)
        if value is None:
            continue
        try:
            delay = float(value) * scale
        except (ValueError, TypeError):
            try:
                when = parsedate_to_datetime(value)
                delay = (when - datetime.now(timezone.utc)).total_seconds()
            except (ValueError, TypeError, OverflowError):
                continue
        if math.isfinite(delay):
            delays.append(max(0, delay))
    return max(delays) if delays else 2 ** attempt + random.uniform(0, .25)


def http_diagnostics(error):
    """Never log arbitrary provider text: it can echo submitted customer data."""
    details = {"http_status": error.code,
               "http_reason": HTTPStatus(error.code).phrase if error.code in HTTPStatus._value2member_map_ else "Nonstandard HTTP error"}
    for name in ("x-request-id", "request-id", "cf-ray"):
        value = error.headers.get(name, "")
        if re.fullmatch(r"[A-Za-z0-9_.:-]{1,128}", value):
            details[name] = value
    # Status, request IDs and a bounded body fingerprint allow correlation without
    # retaining secrets, transcripts, prompts or error messages that echo them.
    try:
        body = error.read(4096)
        details.update(error_body_prefix_bytes=len(body),
                       error_body_prefix_sha256=hashlib.sha256(body).hexdigest())
        try:
            parsed = json.loads(body)
            detail = parsed.get("detail") if isinstance(parsed, dict) else None
            if isinstance(detail, dict) and detail.get("error_type") == "max_tokens_exceeded":
                details["provider_error_type"] = "max_tokens_exceeded"
        except (ValueError, UnicodeError):
            pass
    except (OSError, ValueError):
        details["error_body_unreadable"] = True
    finally:
        error.close()
    return details


def canonical(value):
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"),
                      default=jsonable_encoder, allow_nan=False)


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


def authorized(access):
    access.require("jev.use")
    access.require("calls.read")
    access.require("customers.read")
    for restriction in access.restrictions:
        # Restrictions narrow data scope; the paid capability belongs to the
        # authenticated owner, not to the intersected team/group audience.
        restriction.require("calls.read")
        restriction.require("customers.read")


class EvaluationError(Exception):
    def __init__(self, status, message):
        super().__init__(message)
        self.status = status


class JevProvider:
    def __init__(self, key, *, opener=urlopen, sleep=time.sleep):
        self.key, self.opener, self.sleep = key, opener, sleep

    def evaluate(self, state, questions):
        payload = {"state": state, "questions": questions, "model": MODEL}
        request = Request("https://api.typesafe.ai/v1/systemone", data=canonical(payload).encode(),
                          headers={"Content-Type": "application/json", "Authorization": "Bearer " + self.key})
        started = time.monotonic()
        diagnostic = {"evaluation_id": uuid4().hex, "model": MODEL,
                      "request_bytes": len(request.data), "state_bytes": len(canonical(state).encode()),
                      "question_count": len(questions),
                      "call_count": len(state.get("calls", [])) if isinstance(state, dict) else 0}

        def record(outcome, attempt, **details):
            # Recovery stays visible at production's warning level as well.
            LOGGER.log(logging.INFO if outcome == "ok" and attempt == 0 else logging.WARNING,
                       "jev_provider_attempt %s", canonical({**diagnostic, "outcome": outcome,
                       "attempt": attempt + 1, "retry_count": attempt,
                       "elapsed_ms": round((time.monotonic() - started) * 1000), **details}))

        for attempt in range(3):
            try:
                remaining = PROVIDER_BUDGET_SECONDS - (time.monotonic() - started)
                if remaining <= 0:
                    record("retry_budget_exhausted", attempt)
                    raise EvaluationError("uncertain", "Jev retry budget exhausted; no further automatic replay.")
                with self.opener(request, timeout=remaining) as response:
                    result = json.load(response)
                if (not isinstance(result, dict) or result.get("model") != MODEL
                        or not isinstance(result.get("answers"), dict)
                        or set(result["answers"]) != set(questions)):
                    record("invalid_response", attempt)
                    raise EvaluationError("uncertain", "Provider response was incomplete or used a different model; not automatically replayed.")
                for key, question in questions.items():
                    answer = result["answers"][key]
                    if not isinstance(answer, dict) or answer.get("type") != question["type"]:
                        record("invalid_answer", attempt)
                        raise EvaluationError("uncertain", "Provider returned an invalid answer; not automatically replayed.")
                record("ok", attempt)
                return {k: result[k] for k in ("model", "answers", "usage") if k in result}
            except HTTPError as error:
                delay = retry_delay(error.headers, attempt)
                details = http_diagnostics(error)
                remaining = PROVIDER_BUDGET_SECONDS - (time.monotonic() - started)
                retry = error.code in RETRYABLE_HTTP and attempt < 2 and delay <= 10 and delay + 1 < remaining
                record("http_error", attempt, **details, will_retry=retry,
                       retry_delay_seconds=round(delay, 3) if retry else None)
                if error.code in {400, 422} and details.get("provider_error_type") == "max_tokens_exceeded":
                    raise EvaluationError("input_too_large", "Jev rejected this input as max_tokens_exceeded (32k state plus longest question; 64k total). Split selected calls/context into smaller evidence-complete items and reconcile chronology; do not repeat the unchanged request or treat it as a customer signal. Nothing was truncated.") from None
                if retry:
                    self.sleep(delay)
                    continue
                if error.code in {429, 529}:
                    raise EvaluationError("retry_later", "Provider busy/rate-limited; retry later.") from None
                if error.code == 422:
                    raise EvaluationError("invalid_request", "Jev rejected the question/input shape or token budget. Check criteria or narrow/split the context; nothing was truncated.") from None
                if error.code in {401, 403}:
                    raise EvaluationError("unavailable", "Jev credential was rejected; contact the operator.") from None
                raise EvaluationError("uncertain", "Provider HTTP failure; processing may have occurred. No further automatic replay.") from None
            except (URLError, TimeoutError, OSError, ValueError) as error:
                record("connection_or_response_error", attempt, exception_type=type(error).__name__)
                raise EvaluationError("uncertain", "Provider connection/response was interrupted; processing may have occurred. Not automatically replayed.") from None


class JevService:
    def __init__(self, store, key, *, provider=None):
        self.store = store
        self.provider = provider or JevProvider(key)
        # One bounded executor per API process, shared across requests.
        self.executor = ThreadPoolExecutor(max_workers=4, thread_name_prefix="jev")

    def close(self):
        self.executor.shutdown(wait=True)

    def purge(self):
        with self.store.connection() as connection:
            connection.execute("DELETE FROM jev_evaluation_cache WHERE expires_at <= UTC_TIMESTAMP(6)")

    def sources(self, item, access):
        authorized(access)
        if isinstance(item.source, TextSource):
            state = {"text": item.source.text}
            return state, {"type": "text", "sha256": digest(state)}
        source = item.source
        with self.store.connection() as connection:
            # A single source snapshot includes ownership, call selection and transcript versions.
            connection.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ")
            connection.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY")
            customer = None
            if isinstance(source, CustomerSource):
                fields = list(dict.fromkeys(["record_id", *source.customer_fields]))
                value = QueryRequest(entity="customers", fields=fields,
                                     filters=[{"field": "record_id", "operator": "eq", "value": source.record_id}], page_size=1)
                compiled = self.store.compiler().compile(value, access)
                rows = connection.execute(compiled.statement, compiled.parameters).fetchall(json_columns=compiled.json_fields)
                if not rows:
                    raise EvaluationError("not_found", "Customer unavailable under current access.")
                customer = dict(rows[0])
                clause, parameters = _customer_access_clause(access, alias="customer")
                rows = connection.execute(
                    "SELECT cl.call_id FROM calls cl JOIN customers customer ON customer.record_id=cl.record_id "
                    f"WHERE cl.record_id=%s AND cl.occurred_at>=%s AND cl.occurred_at<%s AND {clause} "
                    "ORDER BY cl.occurred_at,cl.call_id LIMIT 201",
                    (source.record_id, source.calls_from.astimezone(timezone.utc).replace(tzinfo=None),
                     source.calls_until.astimezone(timezone.utc).replace(tzinfo=None), *parameters)).fetchall()
                if len(rows) > 200:
                    raise EvaluationError("narrow_scope", "Scope exceeds 200 calls; narrow the window or evaluate explicit batches. No partial evaluation was sent.")
                ids = [row["call_id"] for row in rows]
            else:
                ids = sorted(set(source.call_ids))
            raw = self.store.calls_get(ids, ["transcript"], access, connection=connection) if ids else {"calls": [], "not_found_call_ids": []}
        if raw["not_found_call_ids"]:
            raise EvaluationError("not_found", "One or more requested calls are unavailable under current access; no partial evaluation was sent.")
        customers = {str(call["metadata"]["record_id"]) for call in raw["calls"]}
        if len(customers) > 1:
            raise EvaluationError("invalid_request", "Keep each customer's context in a separate item.")
        calls, versions, missing = [], [], []
        for call in raw["calls"]:
            if call.get("transcript_status") != "available":
                missing.append(call["call_id"])
                continue
            transcript = call["transcript"]
            metadata = call["metadata"]
            payload = transcript.get("payload") or {}
            segments = payload.get("segments") if isinstance(payload, dict) else None
            evidence = dict(transcript)
            if segments:
                evidence["payload"] = {**payload, "segments": [
                    {"id": f"{call['call_id']}:{transcript.get('version_id')}:{index}", "content": segment}
                    for index, segment in enumerate(segments)]}
            calls.append({"call_id": call["call_id"], "occurred_at": metadata.get("occurred_at"), "evidence": evidence})
            versions.append({"call_id": call["call_id"], "transcript_version_id": metadata.get("transcript_version_id"),
                             "projection_version": metadata.get("projection_version"), "sha256": digest(evidence)})
        # Absence is not a negative signal. Caller can select the available IDs explicitly.
        if missing:
            raise EvaluationError("missing_transcripts", "No evaluation sent: transcripts unavailable for selected calls: " + ", ".join(missing))
        has_customer_fields = isinstance(source, CustomerSource) and bool(source.customer_fields)
        if not calls and not has_customer_fields:
            raise EvaluationError("no_evidence", "No transcripts in the requested scope; no evaluation sent.")
        state = {"record_id": source.record_id if isinstance(source, CustomerSource) else next(iter(customers)), "calls": calls}
        if customer is not None:
            state["customer"] = customer
        return state, {"type": source.type, "record_id": state["record_id"], "calls": versions,
                       "scope": source.model_dump(mode="json"), "sha256": digest(state)}

    def evaluate(self, value, access, refresh_access):
        authorized(access)
        questions = {k: v.model_dump(exclude_none=True) for k, v in value.questions.items()}
        futures = [self.executor.submit(self.item, item, value, questions, access, refresh_access) for item in value.items]
        results = [future.result() for future in futures]
        return {"model": MODEL, "items": results, "complete": all(r["status"] == "ok" for r in results)}

    def item(self, item, request, questions, initial_access, refresh_access):
        started = time.monotonic()
        try:
            access = refresh_access()
            if access.principal_id != initial_access.principal_id:
                raise PermissionError("Identity changed.")
            authorized(access)
            state, sources = self.sources(item, access)
            if item.context is not None:
                state["investigation_context"] = item.context
            question_hash = digest(questions)
            key = digest([MODEL, scope_key(access), state, sources, questions, request.question_version])
            lock = "jev:" + key[:60]
            with self.store.connection() as connection:
                acquired = connection.execute("SELECT GET_LOCK(%s,0) AS acquired", (lock,)).fetchone()["acquired"]
                if not acquired:
                    raise EvaluationError("in_progress", "Identical evaluation is already running; wait before checking again.")
                try:
                    row = connection.execute("SELECT result FROM jev_evaluation_cache WHERE cache_key=%s AND expires_at>UTC_TIMESTAMP(6)", (key,)).fetchone()
                    cached = row["result"] if row else None
                    if isinstance(cached, str):
                        cached = json.loads(cached)
                    if cached and not (cached["status"] == "uncertain" and request.retry_uncertain):
                        return {**cached, "id": item.id, "cache_hit": True, "new_provider_request": False,
                                "elapsed_ms": round((time.monotonic()-started)*1000)}
                    result = {"status": "uncertain", "error": "A previous attempt may have reached Jev. Do not replay automatically.",
                              "sources": sources, "model": MODEL, "question_version": request.question_version,
                              "question_hash": question_hash, "evaluated_at": datetime.now(timezone.utc).isoformat()}
                    self.save(connection, key, access.principal_id, result)
                    connection.commit()  # Durable uncertainty marker before sending, including process crashes.
                    try:
                        evaluated = self.provider.evaluate(state, questions)
                        tokens = (evaluated.get("usage") or {}).get("input_tokens")
                        result = {**result, **evaluated, "status": "ok", "error": None,
                                  "estimated_cost_usd": round(tokens * 0.042 / 1_000_000, 10) if isinstance(tokens, int) else None,
                                  "cost_basis": "Estimate at published $0.042/M input tokens; not an invoice.",
                                  "processing_ms": round((time.monotonic()-started)*1000)}
                        self.save(connection, key, access.principal_id, result)
                    except EvaluationError as error:
                        result.update(status=error.status, error=str(error))
                        if error.status == "uncertain":
                            self.save(connection, key, access.principal_id, result)
                        else:
                            connection.execute("DELETE FROM jev_evaluation_cache WHERE cache_key=%s", (key,))
                    connection.commit()
                    return {**result, "id": item.id, "cache_hit": False, "new_provider_request": True,
                            "elapsed_ms": round((time.monotonic()-started)*1000)}
                finally:
                    connection.execute("SELECT RELEASE_LOCK(%s)", (lock,)).fetchone()
        except PermissionError:
            return {"id": item.id, "status": "forbidden", "error": "Current access does not authorize this evaluation."}
        except EvaluationError as error:
            return {"id": item.id, "status": error.status, "error": str(error)}
        except Exception:
            LOGGER.exception("Jev item failed (source content not logged)")
            return {"id": item.id, "status": "unavailable", "error": "Evaluation failed; inspect service health before retrying."}

    @staticmethod
    def save(connection, key, principal, result):
        connection.execute("INSERT INTO jev_evaluation_cache (cache_key,principal_id,result,expires_at) "
                           "VALUES (%s,%s,%s,UTC_TIMESTAMP(6)+INTERVAL 30 DAY) "
                           "ON DUPLICATE KEY UPDATE result=VALUES(result),expires_at=VALUES(expires_at)",
                           (key, principal, canonical(result)))

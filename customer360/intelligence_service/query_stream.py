"""Materialize an authorized result inside a single read snapshot.

No scheduler or retry queue. A protected cross-process lock prevents duplicate
in-flight reads; disconnect/cancel stops this request's dedicated SQL connection.
"""
from __future__ import annotations

import asyncio
import fcntl
import hashlib
import json
import os
import queue
import re
import threading
import time
import uuid
from contextlib import ExitStack
from dataclasses import asdict
from datetime import datetime, timezone

import mysql.connector
from fastapi import Depends, Header, HTTPException, Request
from fastapi.encoders import jsonable_encoder
from fastapi.responses import StreamingResponse

from customer360.mysql_transport import mysql_connection_options
from .models import QueryRequest, CustomersGetRequest, CallsGetRequest
from .query import page_from_rows


def encode(value):
    return (json.dumps(value, ensure_ascii=False, separators=(",", ":"),
                       default=jsonable_encoder, allow_nan=False) + "\n").encode()


def scope_key(access):
    return json.dumps(asdict(access), sort_keys=True, default=lambda x: sorted(x), separators=(",", ":"))


def tagged_queries(store, operation_id, *, cancel=False):
    """Inspect/stop only an operation's tagged statements, including crash orphans."""
    tag = "/* customer360-read:" + operation_id + " */ "
    control = mysql.connector.connect(**mysql_connection_options(store.settings.database_url),
                                      connection_timeout=5, read_timeout=5, write_timeout=5)
    try:
        cursor = control.cursor(dictionary=True, buffered=True)
        cursor.execute("SELECT ID FROM information_schema.PROCESSLIST WHERE INFO LIKE %s", (tag + "%",))
        rows = cursor.fetchall()
        if cancel:
            for row in rows:
                try:
                    cursor.execute("KILL QUERY " + str(int(row["ID"])))
                except mysql.connector.Error as failure:
                    if failure.errno != 1094:  # Connection already closed.
                        raise
        cursor.close()
        return bool(rows)
    finally:
        control.close()


class QueryRead:
    tool_name = "customer360_query"

    @property
    def audit_arguments(self):
        return {**self.value.model_dump(mode="json"), "all_pages": self.all_rows}

    def __init__(self, store, value, access, all_rows, operation_id, audit_id, call_id):
        self.store, self.value, self.access = store, value, access
        self.all_rows, self.operation_id = all_rows, operation_id
        self.audit_id, self.call_id = audit_id, call_id
        self.messages = queue.Queue()
        self.cancelled = threading.Event()
        self.finished = threading.Event()
        self.connection_lock = threading.Lock()
        self.connection_id = None
        self.tag = "/* customer360-read:" + operation_id + " */ "
        self.folder = store.evidence.root / "active"
        self.folder.mkdir(mode=0o700, parents=True, exist_ok=True)
        fingerprint = hashlib.sha256(encode([self.tool_name, scope_key(access), value.model_dump(mode="json"), all_rows])).hexdigest()
        self.lock_file = open(self.folder / (fingerprint + ".lock"), "a+b")
        try:
            fcntl.flock(self.lock_file, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            self.lock_file.close()
            raise ValueError("An identical retrieval is still running. Wait for or cancel that call; do not launch another copy.")
        self.cancel_path = self.folder / (operation_id + ".cancel")
        self.owner_path = self.folder / (operation_id + ".owner")
        self.lease_path = self.folder / (operation_id + ".lease")
        try:
            self.lock_file.seek(0)
            previous = self.lock_file.read().decode()
            if re.fullmatch(r"[a-f0-9]{32}", previous) and tagged_queries(store, previous, cancel=True):
                raise ValueError("The previous retrieval is still stopping after a lost connection. No duplicate was started.")
            if self.cancel_path.exists():
                raise ValueError("Retrieval was cancelled before dispatch; no query started.")
            fd = os.open(self.owner_path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
            with os.fdopen(fd, "w") as stream:
                json.dump({"principal_id": access.principal_id, "scope": scope_key(access),
                           "fingerprint": fingerprint}, stream)
            self.lease_path.touch(mode=0o600)
            self.lock_file.seek(0)
            self.lock_file.truncate()
            self.lock_file.write(operation_id.encode())
            self.lock_file.flush()
            os.fsync(self.lock_file.fileno())
        except Exception:
            self.lock_file.close()
            raise
        self.thread = threading.Thread(target=self.run, name="query-read-" + operation_id, daemon=True)

    def publish(self, frame):
        while not self.cancelled.is_set():
            try:
                self.messages.put(frame, timeout=.2)
                return
            except queue.Full:
                pass
        raise InterruptedError("Retrieval cancelled")

    def cancel_sql(self):
        self.cancelled.set()
        with self.connection_lock:
            ident = self.connection_id
            if ident is None:
                return
            # Never kill a reused/non-retrieval connection. This standalone
            # connection is kept owned under this lock until it closes.
            control = mysql.connector.connect(**mysql_connection_options(self.store.settings.database_url),
                                              connection_timeout=5, read_timeout=5, write_timeout=5)
            try:
                cursor = control.cursor(dictionary=True, buffered=True)
                cursor.execute("SELECT INFO FROM information_schema.PROCESSLIST WHERE ID=%s", (ident,))
                current = cursor.fetchone()
                if current and str(current.get("INFO") or "").startswith(self.tag):
                    cursor.execute("KILL QUERY " + str(int(ident)))
                cursor.close()
            finally:
                control.close()

    def watch(self):
        while not self.finished.wait(.25):
            # This bounds disconnected/unauthorized ownership, not SQL duration.
            # The worker renews authority throughout a healthy long retrieval.
            try:
                if time.time() - self.lease_path.stat().st_mtime > 90:
                    self.cancelled.set()
            except FileNotFoundError:
                self.cancelled.set()
            if self.cancel_path.exists() or self.cancelled.is_set():
                try:
                    self.cancel_sql()
                except Exception:
                    # Keep ownership/duplicate lock until execution actually ends.
                    pass

    def run(self):
        connection = None
        writer = None
        resources = ExitStack()
        started = datetime.now(timezone.utc)
        clock = time.monotonic()
        count = 0
        error = None
        end = None
        watcher = threading.Thread(target=self.watch, daemon=True)
        watcher.start()
        try:
            writer = self.store.evidence.writer("query-jsonl-v1")
            # Use the existing pool capacity; streaming must not create an
            # unbounded parallel-query path alongside normal requests.
            connection = resources.enter_context(self.store.pool.dedicated_read())
            with self.connection_lock:
                self.connection_id = connection.connection_id
            wrapped = connection
            wrapped.execute("SET TRANSACTION ISOLATION LEVEL REPEATABLE READ").fetchall()
            wrapped.execute("START TRANSACTION WITH CONSISTENT SNAPSHOT, READ ONLY").fetchall()
            snapshot_at = datetime.now(timezone.utc)
            def send(frame):
                if self.cancelled.is_set():
                    raise InterruptedError("Retrieval cancelled")
                writer.write(encode(frame))
                self.publish(frame)
            for frame in self.frames(wrapped):
                if frame["type"] == "end":
                    end = {**frame, "operation_id": self.operation_id}
                else:
                    if frame["type"] == "meta":
                        frame.update(operation_id=self.operation_id, snapshot_at=snapshot_at.isoformat())
                    send(frame)
                    if frame["type"] == "row":
                        count += 1
            if end is None:
                raise ValueError("Retrieval did not produce a completion marker")
        except Exception as failure:
            error = failure
            end = {"type":"end", "complete":False, "rows":count,
                   "has_more":True, "next_cursor":None, "operation_id":self.operation_id,
                   "error":"Retrieval cancelled" if self.cancelled.is_set() else
                           (str(failure) if isinstance(failure,(ValueError,PermissionError)) else
                            "Retrieval failed; partial evidence is not complete. No automatic replay.")}
        finally:
            with self.connection_lock:
                if connection is not None:
                    try:
                        resources.close()
                    except Exception:
                        pass
                self.connection_id = None
            try:
                if writer is None:
                    raise RuntimeError("Evidence writer unavailable")
                writer.write(encode(end))
                reference = writer.finish()
                self.store.record_bot_tool_call(
                    tool_call_id=self.call_id, audit_turn_id=self.audit_id,
                    principal_id=self.access.principal_id, tool_name=self.tool_name,
                    arguments=self.audit_arguments,
                    succeeded=error is None, rows_returned=count, response_bytes=reference["bytes"],
                    response=reference, has_more=end["has_more"], next_cursor=end["next_cursor"],
                    was_truncated=False, duration_ms=round((time.monotonic()-clock)*1000),
                    error_code=type(error).__name__ if error else None,
                    error_text=end.get("error"), started_at=started)
                if not self.cancelled.is_set():
                    self.publish(end)
            except Exception:
                if not self.cancelled.is_set():
                    try:
                        self.publish({"type":"end","complete":False,"rows":count,
                                      "error":"Retrieval metadata could not be finalized; do not treat this export as complete."})
                    except InterruptedError:
                        pass
            finally:
                if writer is not None:
                    writer.abort()
                self.owner_path.unlink(missing_ok=True)
                self.lease_path.unlink(missing_ok=True)
                self.lock_file.close()
                self.finished.set()

    def frames(self, connection):
        compiled = self.store.compiler().compile(self.value, self.access, all_rows=self.all_rows)
        yield {"type":"meta","entity":self.value.entity,"fields":list(compiled.output_fields)}
        rows = connection.execute(self.tag+compiled.statement,compiled.parameters).fetchall(json_columns=compiled.json_fields)
        has_more = not self.all_rows and len(rows)>compiled.page_size
        if has_more:
            rows = rows[:compiled.page_size]
        count = len(rows)
        for row in rows:
            if self.cancelled.is_set():
                raise InterruptedError("Retrieval cancelled")
            yield {"type":"row","row":row}
        page = page_from_rows(self.value, compiled,
                             [{}] * (compiled.page_size + 1) if has_more else [])
        yield {"type": "end", "complete": True, "rows": count,
               "has_more": has_more, "next_cursor": page.next_cursor}


class DetailRead(QueryRead):
    """Existing detail builders, one record at a time on the owned transaction."""
    @property
    def tool_name(self):
        return "customer360_customers_get" if isinstance(self.value, CustomersGetRequest) else "customer360_calls_get"

    @property
    def audit_arguments(self):
        return self.value.model_dump(mode="json")

    def frames(self, connection):
        from .catalog import EVENT_TIME_SEMANTICS
        customers = isinstance(self.value, CustomersGetRequest)
        key, id_key = ("customers", "customer_ids") if customers else ("calls", "call_ids")
        requested = getattr(self.value, id_key)
        metadata = {"type": "meta", "entity": key, "record_type": key,
                    "schema_version": "2.0", "requested_" + id_key: requested}
        if customers:
            metadata.update(event_time_semantics=EVENT_TIME_SEMANTICS)
        else:
            metadata["include"] = self.value.include
        yield metadata
        operation = self
        class TaggedConnection:
            def execute(self, statement, parameters=()):
                if operation.cancelled.is_set():
                    raise InterruptedError("Retrieval cancelled")
                return connection.execute(operation.tag + statement, parameters)
        scoped = TaggedConnection()
        if self.cancelled.is_set():
            raise InterruptedError("Retrieval cancelled")
        if customers:
            result = self.store.customers_get(requested, self.access, connection=scoped)
        else:
            result = self.store.calls_get(requested, self.value.include, self.access, connection=scoped)
        for row in result[key]:
            yield {"type": "row", "row": row}
        missing_key = "not_found_" + id_key
        yield {"type": "end", "complete": True, "rows": len(result[key]), "has_more": False,
               "next_cursor": None, missing_key: result[missing_key]}


def register(app, store, retrieval_access):
    def validate_query(value, access):
        store.compiler().compile(value, access)

    async def response(value, access, all_rows, operation_id, audit_id, call_id):
        if store.evidence is None:
            raise HTTPException(503,"Durable evidence storage is not configured")
        if not re.fullmatch(r"[a-f0-9]{32}", operation_id):
            raise HTTPException(400,"Invalid retrieval identity")
        try:
            if isinstance(value, QueryRequest):
                await asyncio.to_thread(validate_query, value, access)
                read_type = QueryRead
            else:
                access.require("customers.read" if isinstance(value, CustomersGetRequest) else "calls.read")
                read_type = DetailRead
            operation = await asyncio.to_thread(read_type, store, value, access, all_rows, operation_id,
                                                audit_id, call_id or "stream-" + uuid.uuid4().hex)
        except PermissionError as error:
            raise HTTPException(403, str(error)) from error
        except ValueError as error:
            raise HTTPException(409, str(error)) from error
        operation.thread.start()
        async def body():
            try:
                while True:
                    try:
                        frame = await asyncio.to_thread(operation.messages.get, True, 5)
                    except queue.Empty:
                        if operation.finished.is_set():
                            break
                        yield encode({"type":"heartbeat", "operation_id":operation.operation_id})
                        continue
                    yield encode(frame)
                    if frame.get("type") == "end":
                        break
            finally:
                if not operation.finished.is_set():
                    operation.cancelled.set()
        return StreamingResponse(body(), media_type="application/x-ndjson",
                                 headers={"X-Accel-Buffering":"no", "Content-Encoding":"identity"})

    @app.post("/v2/customers/get/stream")
    async def stream_customers(value: CustomersGetRequest, access=Depends(retrieval_access),
                               x_customer360_operation_id: str = Header(),
                               x_customer360_audit_turn_id: str | None = Header(default=None),
                               x_customer360_tool_call_id: str | None = Header(default=None)):
        return await response(value, access, True, x_customer360_operation_id,
                              x_customer360_audit_turn_id, x_customer360_tool_call_id)

    @app.post("/v2/calls/get/stream")
    async def stream_calls(value: CallsGetRequest, access=Depends(retrieval_access),
                           x_customer360_operation_id: str = Header(),
                           x_customer360_audit_turn_id: str | None = Header(default=None),
                           x_customer360_tool_call_id: str | None = Header(default=None)):
        return await response(value, access, True, x_customer360_operation_id,
                              x_customer360_audit_turn_id, x_customer360_tool_call_id)

    @app.post("/v2/query/stream")
    async def stream_query(value: QueryRequest, request: Request,
                           access=Depends(retrieval_access),
                           x_customer360_all_pages: bool = Header(default=False),
                           x_customer360_operation_id: str = Header(),
                           x_customer360_audit_turn_id: str | None = Header(default=None),
                           x_customer360_tool_call_id: str | None = Header(default=None)):
        return await response(value, access, x_customer360_all_pages, x_customer360_operation_id,
                              x_customer360_audit_turn_id, x_customer360_tool_call_id)

    @app.post("/v2/query/stream/{operation_id}/authorize")
    def authorize_query(operation_id: str, access=Depends(retrieval_access)):
        if store.evidence is None or not re.fullmatch(r"[a-f0-9]{32}", operation_id):
            raise HTTPException(404,"Retrieval unavailable")
        folder = store.evidence.root / "active"
        try:
            identity = json.loads((folder / (operation_id + ".owner")).read_text())
        except FileNotFoundError:
            return {"status":"settled"}
        if identity.get("principal_id") != access.principal_id:
            raise HTTPException(403,"Retrieval belongs to another principal")
        if identity.get("scope") != scope_key(access):
            (folder / (operation_id + ".cancel")).touch(mode=0o600)
            raise HTTPException(403,"Access changed; retrieval stopped. Request fresh data under current access.")
        (folder / (operation_id + ".lease")).touch(mode=0o600)
        return {"status":"authorized"}

    @app.post("/v2/query/stream/{operation_id}/cancel")
    def cancel_query(operation_id: str, access=Depends(retrieval_access)):
        if store.evidence is None or not re.fullmatch(r"[a-f0-9]{32}", operation_id):
            raise HTTPException(404,"Retrieval unavailable")
        folder = store.evidence.root / "active"
        folder.mkdir(mode=0o700,parents=True,exist_ok=True)
        owner = folder / (operation_id + ".owner")
        try:
            identity = json.loads(owner.read_text())
        except FileNotFoundError:
            # Remember cancellation arriving just before the stream's POST.
            (folder / (operation_id + ".cancel")).touch(mode=0o600)
            return {"status":"settled"}
        if identity.get("principal_id") != access.principal_id:
            raise HTTPException(403,"Retrieval belongs to another principal")
        marker = folder / (operation_id + ".cancel")
        marker.touch(mode=0o600,exist_ok=True)
        # Also handles a dead API process whose watcher no longer exists.
        running = tagged_queries(store, operation_id, cancel=True)
        if not running:
            # A crashed process cannot remove its owner file. A free fingerprint
            # lock plus no tagged SQL is positive settlement evidence.
            fingerprint = identity.get("fingerprint", "")
            if re.fullmatch(r"[a-f0-9]{64}", fingerprint):
                with open(folder / (fingerprint + ".lock"), "a+b") as lock:
                    try:
                        fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    except BlockingIOError:
                        pass
                    else:
                        owner.unlink(missing_ok=True)
                        (folder / (operation_id + ".lease")).unlink(missing_ok=True)
                        return {"status":"settled"}
        return {"status":"cancellation_requested"}

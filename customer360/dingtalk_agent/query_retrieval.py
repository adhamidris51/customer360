"""Streaming retrieval presentation through existing workspace files and native waits."""
from __future__ import annotations

import asyncio
import logging
import uuid
import threading
import time
from contextlib import ExitStack

from .intelligence_client import IntelligenceClientError
from .retrieval_workspace import (RetrievalArtifact, INLINE_CHARACTERS, encoded,
                                  customer_evidence, _RECORD_LAYOUTS)


async def retrieve(worker, thread_id, options, audit_id, call_id, *, output, all_pages,
                   tool="customer360_query"):
    current_task = asyncio.current_task()
    if current_task is not None:
        current_task._customer360_sql_stream = True
    runtime = worker._thread_runtime.get(thread_id)
    if runtime is None:
        raise IntelligenceClientError("Retrieval workspace is unavailable.")
    access = await worker._fresh_thread_access(thread_id)
    operation_id = uuid.uuid4().hex
    metadata = {"retrieval_id": operation_id, "entity":options.get("entity")}
    end = None
    inline = []
    inline_size = 0
    key = {"customer360_query": "rows", "customer360_customers_get": "customers", "customer360_calls_get": "calls"}[tool]
    stream_method = {"rows": "stream_query", "customers": "stream_customers", "calls": "stream_calls"}[key]
    artifact = RetrievalArtifact(runtime.cwd, key)
    original = RetrievalArtifact(runtime.cwd, "customer-originals") if key == "customers" else None
    stop_reader = threading.Event()
    frame_lock = threading.Lock()
    loop = asyncio.get_running_loop()
    renewed_at = time.monotonic()
    def receive(value):
        nonlocal end, inline, inline_size
        if stop_reader.is_set():
            raise InterruptedError("Retrieval reader cancelled")
        kind = value.get("type")
        if kind == "meta":
            metadata.update({k:v for k,v in value.items() if k != "type"})
        elif kind == "row":
            row = value["row"]
            if original is not None:
                original.append(row)
                row = customer_evidence(row)
            artifact.append(row)
            if inline is not None:
                inline_size += len(encoded(row))
                if inline_size > INLINE_CHARACTERS or all_pages or output == "file":
                    inline = None
                else:
                    inline.append(row)
        elif kind == "end":
            end = value
        elif kind != "heartbeat":
            raise ValueError("Unsupported query stream frame")
    def frame(value):
        nonlocal renewed_at
        if time.monotonic() - renewed_at >= 20:
            refreshed = asyncio.run_coroutine_threadsafe(worker._fresh_thread_access(thread_id), loop).result(timeout=30)
            worker.intelligence.authorize_query(operation_id, refreshed)
            renewed_at = time.monotonic()
        with frame_lock:
            receive(value)
    async def cancel():
        # Refresh via the existing authority, never invent or prolong credentials.
        refreshed = await worker._fresh_thread_access(thread_id)
        for _ in range(8):
            result = await asyncio.to_thread(worker.intelligence.cancel_query, operation_id, refreshed)
            if result.get("status") == "settled":
                return
            await asyncio.sleep(.5)
        raise IntelligenceClientError("Cancellation remains unconfirmed; do not duplicate this retrieval.")
    with ExitStack() as files:
        files.enter_context(artifact.write())
        if original is not None:
            files.enter_context(original.write())
        task = asyncio.create_task(asyncio.to_thread(
            getattr(worker.intelligence, stream_method), options, access, operation_id=operation_id,
            on_frame=frame, all_pages=all_pages, audit_turn_id=audit_id, tool_call_id=call_id))
        try:
            await asyncio.shield(task)
        except BaseException:
            with frame_lock:
                stop_reader.set()
            try:
                await asyncio.shield(cancel())
            finally:
                # Do not close/remove a file while the synchronous reader writes it.
                try:
                    await asyncio.wait_for(asyncio.shield(task), timeout=worker.intelligence.timeout_seconds + 5)
                except Exception:
                    # No future callback can write after stop_reader under the
                    # same lock. A stalled socket may finish independently.
                    pass
            raise
    if end is None:
        raise IntelligenceClientError("Query stream did not provide completion state.")
    complete = bool(end.get("complete"))
    metadata.update(complete=complete, returned_count=artifact.count,
                    has_more=end.get("has_more", not complete), next_cursor=end.get("next_cursor"),
                    error=end.get("error"), consistency="One consistent database snapshot at snapshot_at; request a new retrieval for fresh data.")
    for name in ("not_found_customer_ids", "not_found_call_ids"):
        if name in end:
            metadata[name] = end[name]
    if original is not None:
        metadata["original_records"] = {**original.manifest(), "complete": complete}
        metadata["presentation"] = "Complete record data."
    if end.get("next_cursor"):
        metadata["next_request"] = {**options, "cursor":end["next_cursor"]}
    if inline is not None and complete:
        try:
            artifact.discard()
        except (OSError, ValueError):
            # Housekeeping must not turn a successful retrieval into a failure.
            logging.getLogger(__name__).warning("Inline retrieval copy cleanup failed", exc_info=True)
        return {**metadata, key:inline}
    return {**metadata, "records_file":{**artifact.manifest(), "complete":complete},
            "record_type":key, "record_layout":_RECORD_LAYOUTS.get(key, {"fields":metadata.get("fields", []),
             "description":"One query row per line."}),
            "coverage":("All requested accessible records" if key != "rows" else
                        "All remaining matches" if all_pages else "Requested page") if complete else "Partial; do not use as complete totals"}

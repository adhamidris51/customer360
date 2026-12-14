"""Refreshable retrieval schemas backed by the worker's existing scoped handler.

The stdio MCP process has no data credentials. A private Unix socket binds it to
its configured conversation/workspace; the worker still owns authorization,
renewal, audit, pagination and complete file exports.
"""
from __future__ import annotations

import argparse
import asyncio
import json
import logging
import secrets
import socket
import sys
import tempfile
import threading
from pathlib import Path

from .dws_connections import save_json, load_json
from .retrieval_workspace import workspace_tool_contract

NAMES = frozenset({"customer360_catalog", "customer360_customers_get", "customer360_calls_get", "customer360_query", "jev_evaluate"})
GUIDANCE = ''

class RetrievalMcp:
    def __init__(self, worker):
        self.worker = worker
        self.directory = None
        self.server = None
        self.bindings = {}
        self.accesses = {}
        self.lock = asyncio.Lock()

    async def configure(self, access, runtime):
        async with self.lock:
            if self.server is None:
                self.directory = tempfile.TemporaryDirectory(prefix="customer360-data-")
                self.path = Path(self.directory.name) / "socket"
                self.server = await asyncio.start_unix_server(self.handle, path=str(self.path))
                self.path.chmod(0o600)
            identity = (access.principal_id, access.role, access.workspace_id, str(runtime.cwd))
            token = next((key for key, value in self.bindings.items() if value == identity), None)
            if token is None:
                token = secrets.token_hex(24)
                self.bindings[token] = identity
            context = Path(self.directory.name) / (token + ".json")
            save_json(context, {"socket": str(self.path), "binding": token})
            self.accesses[token] = access
        return {"mcp_servers.customer360_data": {
            "command": "python3", "args": ["-P", "-m", "customer360.dingtalk_agent.retrieval_mcp", "--context", str(context)],
            "cwd": "/app", "env": {}, "enabled": True,
            "default_tools_approval_mode": "approve", "startup_timeout_sec": 10,
            # all_pages can legitimately outlive an individual API request. The
            # underlying HTTP calls retain their own bounds and turn cancellation.
            "tool_timeout_sec": 86400,
        }}

    async def close(self):
        if self.server:
            self.server.close()
            await self.server.wait_closed()
            self.server = None
        if self.directory:
            self.directory.cleanup()
            self.directory = None
        self.bindings.clear()
        self.accesses.clear()

    async def handle(self, reader, writer):
        try:
            size = int.from_bytes(await reader.readexactly(4), "big")
            if size > 32 * 1024 * 1024:
                raise ValueError("Retrieval request is too large.")
            request = json.loads(await reader.readexactly(size))
            dispatch = asyncio.create_task(self.dispatch(request))
            disconnected = asyncio.create_task(reader.read(1))
            try:
                done, _ = await asyncio.wait({dispatch, disconnected}, return_when=asyncio.FIRST_COMPLETED)
                if disconnected in done and not dispatch.done():
                    dispatch.cancel()
                    await asyncio.gather(dispatch, return_exceptions=True)
                    writer.close()
                    await writer.wait_closed()
                    return
                result = await dispatch
            finally:
                disconnected.cancel()
                if not dispatch.done():
                    dispatch.cancel()
                    await asyncio.gather(dispatch, return_exceptions=True)
        except asyncio.CancelledError:
            writer.close()
            await writer.wait_closed()
            raise
        except Exception as error:
            from .intelligence_client import IntelligenceClientError
            if isinstance(error, (ValueError, IntelligenceClientError)):
                message = str(error)
            else:
                logging.getLogger(__name__).exception("Retrieval MCP request failed")
                message = "The intelligence service could not complete the request."
            result = {"isError": True, "content": [{"type": "text", "text": message}]}
        try:
            payload = json.dumps(result, ensure_ascii=False).encode()
            writer.write(len(payload).to_bytes(4, "big") + payload)
            await writer.drain()
        finally:
            writer.close()
            await writer.wait_closed()

    async def dispatch(self, request):
        identity = self.bindings.get(request.get("binding"))
        if identity is None:
            raise ValueError("Retrieval identity is unavailable.")
        if request.get("method") == "tools/list":
            tools = await asyncio.to_thread(self.worker.intelligence.tool_contract, force_reload=True)
            # Optional schemas are principal-scoped, outside the immutable dynamic
            # contract fingerprint. Existing conversations keep their exact session.
            if hasattr(self.worker.intelligence, "jev_tool_contract"):
                access = self.accesses[request["binding"]]
                matches = [t for t, a in self.worker._thread_access.items()
                           if (a.principal_id, a.role, a.workspace_id,
                               str(self.worker._thread_runtime[t].cwd) if t in self.worker._thread_runtime else None) == identity]
                if len(matches) == 1:
                    access = await self.worker._fresh_thread_access(matches[0])
                from .intelligence_client import IntelligenceClientError
                try:
                    optional = await asyncio.to_thread(self.worker.intelligence.jev_tool_contract, access)
                    tools = [*tools, *optional]
                except IntelligenceClientError:
                    logging.getLogger(__name__).warning("Optional Jev capability discovery unavailable")
            return {"tools": workspace_tool_contract([t for t in tools if t["name"] in NAMES])}
        if request.get("method") != "tools/call":
            raise ValueError("Unknown retrieval method.")
        params = request.get("params") or {}
        name, arguments = params.get("name"), params.get("arguments", {})
        if name not in NAMES or not isinstance(arguments, dict):
            raise ValueError("Unknown retrieval tool or invalid arguments.")
        matches = [thread for thread, access in self.worker._thread_access.items()
                   if (access.principal_id, access.role, access.workspace_id,
                       str(self.worker._thread_runtime[thread].cwd) if thread in self.worker._thread_runtime else None) == identity]
        if len(matches) != 1:
            raise ValueError("Retrieval requires its active conversation.")
        thread = matches[0]
        audit = self.worker._thread_audit_ids.get(thread)
        call_id = "data-" + secrets.token_hex(12)
        async def retrieve():
            self.worker.record_runtime_event(audit, "worker/toolRequested", {
                "threadId": thread, "callId": call_id, "namespace": "customer360_data",
                "tool": name, "arguments": ({"item_count": len(arguments.get("items", [])),
                    "question_version": arguments.get("question_version")} if name == "jev_evaluate" else arguments)})
            return await self.worker._retrieve_for_workspace(thread, name, arguments, audit, call_id)
        task = asyncio.create_task(retrieve(), name=f"customer360-tool:{thread}")
        self.worker._tool_tasks.add(task)
        task.add_done_callback(self.worker._tool_tasks.discard)
        result = await task
        return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}


def forward(context, message, *, sockets=None, socket_lock=None, cancelled=None):
    config = load_json(context)
    payload = json.dumps({**message, "binding": config["binding"]}).encode()
    with socket.socket(socket.AF_UNIX, socket.SOCK_STREAM) as connection:
        if sockets is not None:
            with socket_lock:
                if cancelled is not None and cancelled.is_set():
                    raise InterruptedError("Retrieval cancelled before dispatch")
                sockets[message['id']] = connection
                # Registration, connect and dispatch are atomic against cancellation.
                connection.connect(config["socket"])
                connection.sendall(len(payload).to_bytes(4, "big") + payload)
        else:
            connection.connect(config["socket"])
            connection.sendall(len(payload).to_bytes(4, "big") + payload)
        with connection.makefile("rb") as stream:
            size = int.from_bytes(stream.read(4), "big")
            return json.loads(stream.read(size))


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("--context", required=True, type=Path)
    args = parser.parse_args()
    sockets, tasks = {}, {}
    lock = threading.Lock()
    output_lock = threading.Lock()
    def answer(message, cancelled):
        try:
            result = forward(args.context, message, sockets=sockets, socket_lock=lock, cancelled=cancelled)
        except Exception:
            result = {"isError": True, "content": [{"type":"text", "text":"Retrieval stopped or worker unavailable; inspect completion before retrying."}]}
        finally:
            with lock:
                sockets.pop(message['id'], None)
                tasks.pop(message['id'], None)
        with output_lock:
            print(json.dumps({"jsonrpc":"2.0","id":message['id'],"result":result}),flush=True)
    for line in sys.stdin:
        message = json.loads(line)
        if "id" not in message:
            if message.get('method') == 'notifications/cancelled':
                with lock:
                    ident = (message.get('params') or {}).get('requestId')
                    if ident in tasks:
                        tasks[ident].set()
                    connection = sockets.get(ident)
                    if connection:
                        try:
                            connection.shutdown(socket.SHUT_RDWR)
                        except OSError:
                            pass
            continue
        method = message.get("method")
        if method == "initialize":
            result = {"protocolVersion": message.get("params", {}).get("protocolVersion", "2024-11-05"),
                      "capabilities": {"tools": {}}, "serverInfo": {"name": "customer360_data", "version": "1"}}
        elif method == "ping":
            result = {}
        else:
            cancelled = threading.Event()
            task = threading.Thread(target=answer,args=(message,cancelled),daemon=True)
            with lock:
                tasks[message['id']] = cancelled
            task.start()
            continue
        with output_lock:
            print(json.dumps({"jsonrpc": "2.0", "id": message["id"], "result": result}), flush=True)
    with lock:
        for cancelled in tasks.values():
            cancelled.set()
        for connection in sockets.values():
            try:
                connection.shutdown(socket.SHUT_RDWR)
            except OSError:
                pass


if __name__ == "__main__":
    main()

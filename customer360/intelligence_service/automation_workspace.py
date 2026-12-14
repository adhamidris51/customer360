"""Authorized chat authoring in the existing persistent automation folder."""
from __future__ import annotations

import hashlib
import os
from pathlib import Path
import stat
import uuid
from typing import Literal

from pydantic import Field

from customer360.dingtalk_agent.workspace_files import workspace_directory, WorkspaceFileError
from .models import StrictModel


class WorkspaceOperation(StrictModel):
    operation: Literal["list", "read", "write", "remove"]
    path: str = ""
    content: str | None = None
    expected_sha256: str | None = Field(default=None, pattern=r"^(?:[a-f0-9]{64})?$")


def _parts(path):
    if path == "":
        return ()
    parts = tuple(path.split("/"))
    if any(p in {"", ".", ".."} or "\\" in p or "\0" in p for p in parts):
        raise WorkspaceFileError("Use a relative workflow path without traversal.")
    return parts


def _read(directory, name):
    fd = os.open(name, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK, dir_fd=directory)
    with os.fdopen(fd, "rb") as source:
        info = os.fstat(source.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_nlink != 1:
            raise WorkspaceFileError("Only regular files without hard links are supported.")
        return source.read()


def operate(root, operation):
    parts = _parts(operation.path)
    if parts and parts[0] == "runs" and operation.operation in {"write", "remove"}:
        raise WorkspaceFileError("Run history is read-only. Write reusable files outside runs/.")
    if operation.operation == "list":
        with workspace_directory(root, parts) as directory:
            entries = []
            for name in sorted(os.listdir(directory)):
                info = os.stat(name, dir_fd=directory, follow_symlinks=False)
                kind = "directory" if stat.S_ISDIR(info.st_mode) else "file" if stat.S_ISREG(info.st_mode) else "unsupported"
                entries.append({"name": name, "kind": kind, "bytes": info.st_size})
        return {"path": operation.path, "entries": entries}
    if not parts:
        raise WorkspaceFileError("Choose a file inside the workflow folder.")
    writing = operation.operation == "write"
    with workspace_directory(root, parts[:-1], create=writing) as directory:
        try:
            previous = _read(directory, parts[-1])
        except FileNotFoundError:
            previous = None
        digest = hashlib.sha256(previous).hexdigest() if previous is not None else ""
        if operation.operation == "read":
            if previous is None:
                raise WorkspaceFileError("Workflow file does not exist.")
            return {"path": operation.path, "sha256": digest, "content": previous.decode("utf-8")}
        if operation.expected_sha256 is None or operation.expected_sha256 != digest:
            raise WorkspaceFileError("File changed or expected_sha256 missing. Read it first; use an empty hash to create a new file.")
        if operation.operation == "remove":
            if previous is not None:
                os.unlink(parts[-1], dir_fd=directory)
            return {"path": operation.path, "removed": previous is not None}
        if operation.content is None:
            raise WorkspaceFileError("Provide complete UTF-8 text content for write.")
        content = operation.content.encode("utf-8")
        temporary = ".write-" + uuid.uuid4().hex
        try:
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=directory)
            with os.fdopen(fd, "wb") as output:
                output.write(content)
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, parts[-1], src_dir_fd=directory, dst_dir_fd=directory)
        finally:
            try:
                os.unlink(temporary, dir_fd=directory)
            except FileNotFoundError:
                pass
        return {"path": operation.path, "sha256": hashlib.sha256(content).hexdigest(), "bytes": len(content)}


def workspace_control(service, actor, origin, task, operations):
    # Management visibility does not grant another employee's working files.
    if actor != task["owner_id"]:
        raise PermissionError("Workflow files belong to the task owner.")
    task_origin = task["definition"].get("origin") or {}
    if origin["kind"] == "group" and (task_origin.get("kind"), task_origin.get("id")) != ("group", origin["id"]):
        raise PermissionError("This workflow is not shared with the current group.")
    if task["definition"].get("selection") is not None:
        raise ValueError("Historical workflows are read-only.")
    if not operations:
        raise ValueError("Provide workspace operations; batch related files in one request.")
    writes = any(op.operation in {"write", "remove"} for op in operations)
    if writes:
        from .automation_store import execution_permission
        service.grant(actor).require(execution_permission(task["definition"]))
    files_root = Path(os.environ.get("CUSTOMER360_AUTOMATION_FILES_ROOT", "/var/lib/customer360-agent/runtime/automations"))
    root = files_root.parent / "workflows"
    key = hashlib.sha256((task["owner_id"] + "\0" + task["automation_id"]).encode()).hexdigest()
    with service.db.connection() as c:
        # Same row lock used by claim: no new manager starts during a file edit.
        c.execute("SELECT automation_id FROM automations WHERE automation_id=%s FOR UPDATE", (task["automation_id"],)).fetchone()
        active = c.execute("""SELECT j.run_id,j.status FROM automation_jobs j JOIN automation_runs r
            ON r.run_id=j.run_id WHERE r.automation_id=%s AND j.phase IN ('task','consolidate')
            AND j.status IN ('running','uncertain')""", (task["automation_id"],)).fetchall()
        if writes and active:
            return {"automation_id": task["automation_id"], "status": "busy", "active_runs": active, "results": []}
        root.mkdir(mode=0o700, parents=True, exist_ok=True)
        with workspace_directory(root, (key,), create=True):
            pass
        results = []
        for operation in operations:
            try:
                result = operate(root / key, operation)
                results.append({"operation": operation.operation, **result})
            except (OSError, ValueError) as error:
                results.append({"operation": operation.operation, "path": operation.path, "error": str(error)})
                break  # Earlier successes remain; batches do not claim atomicity.
        return {"automation_id": task["automation_id"], "status": "error" if "error" in results[-1] else "ok",
                "active_runs": active, "results": results}

"""Evidence presentation and complete, atomic retrieval artifacts.

Projection changes presentation only. Original customer records are saved alongside
the evidence view; unknown fields, missing values and contradictory sources survive.
"""
from __future__ import annotations

from .workspace_layout import dated_folder

import json
import hashlib
import os
import uuid
from contextlib import contextmanager
from pathlib import Path
from typing import Iterator

from .workspace_files import workspace_directory

# Keep ordinary profiles and calls on the direct-tool path. This controls
# delivery, not evidence coverage: larger responses remain complete in files.
INLINE_CHARACTERS = 128000

_RECORD_LAYOUTS = {"customers":{"record_id":"ID","data_payload":"Attributes","events":"History"},
                   "calls":{"metadata":"Call metadata","transcript":"Transcript"}}

def customer_evidence(record):
    return dict(record)

def encoded(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


class RetrievalArtifact:
    """One JSON value per line; incomplete writes never become complete files."""
    def __init__(self, root: Path, label: str, *, reusable: bool = False):
        self.root = root
        self.label = label
        self.reusable = reusable
        self.digest = hashlib.sha256()
        self.name = f"{label}-{uuid.uuid4().hex}.jsonl"
        self.folder = ("retrievals", "automation-context") if reusable else dated_folder("retrievals")
        self.count = 0
        self.bytes = 0

    @contextmanager
    def write(self) -> Iterator["RetrievalArtifact"]:
        with workspace_directory(self.root, self.folder, create=True) as directory:
            temporary = f".{self.name}.part"
            fd = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW,
                         0o600, dir_fd=directory)
            try:
                with os.fdopen(fd, "w", encoding="utf-8") as self.stream:
                    yield self
                    self.stream.flush()
                    os.fsync(self.stream.fileno())
                if self.reusable:
                    self.name = f"{self.label}-{self.digest.hexdigest()}.jsonl"
                    if not self._existing_matches(directory):
                        os.replace(temporary, self.name, src_dir_fd=directory, dst_dir_fd=directory)
                else:
                    os.link(temporary, self.name, src_dir_fd=directory,
                            dst_dir_fd=directory, follow_symlinks=False)
            finally:
                try:
                    os.unlink(temporary, dir_fd=directory)
                except FileNotFoundError:
                    pass

    def _existing_matches(self, directory: int) -> bool:
        try:
            fd = os.open(self.name, os.O_RDONLY | os.O_NOFOLLOW, dir_fd=directory)
        except FileNotFoundError:
            return False
        with os.fdopen(fd, "rb") as stream:
            return hashlib.file_digest(stream, "sha256").digest() == self.digest.digest()

    def discard(self) -> None:
        """Remove an unreferenced inline-result copy, never its source data."""
        with workspace_directory(self.root, self.folder) as directory:
            try:
                os.unlink(self.name, dir_fd=directory)
            except FileNotFoundError:
                pass

    def append(self, record: object) -> None:
        line = encoded(record) + "\n"
        self.stream.write(line)
        if self.reusable:
            self.digest.update(line.encode("utf-8"))
        self.count += 1
        self.bytes += len(line.encode("utf-8"))

    def manifest(self) -> dict[str, object]:
        return {"path": "/".join((*self.folder, self.name)), "format": "jsonl",
                "records": self.count, "bytes": self.bytes, "complete": True}


def present_result(root: Path, tool: str, result: dict[str, object],
                   *, output: str = "auto") -> dict[str, object]:
    key = {"customer360_customers_get": "customers", "customer360_calls_get": "calls",
           "customer360_query": "rows"}.get(tool)
    if key is None:
        return result
    values = result.get(key, [])
    metadata = {name: value for name, value in result.items() if name != key}
    if tool == "customer360_customers_get":
        original = RetrievalArtifact(root, "customer-originals")
        with original.write():
            for value in values:
                original.append(value)
        metadata["original_records"] = original.manifest()
        metadata["presentation"] = "Complete record data."
        values = [customer_evidence(value) for value in values]
    presented = {**metadata, key: values}
    if output == "auto" and len(encoded(presented)) <= INLINE_CHARACTERS:
        return presented
    artifact = RetrievalArtifact(root, key)
    with artifact.write():
        for value in values:
            artifact.append(value)
    return {**metadata, "records_file": artifact.manifest(),
            "record_type": key,
            "record_layout": _RECORD_LAYOUTS.get(key, {
                "fields": list(values[0]) if values else [],
                "description": "Each line is a query row with selected field names or group fields and metric aliases as its top-level keys.",
            }),
            "delivery": "Complete records are in the workspace file, not in this message. "
                        "Read with python3; inspect relevant evidence before conclusions."}


def workspace_tool_contract(tools: list[dict[str, object]]) -> list[dict[str, object]]:
    """Worker-owned file options stay out of the API query contract."""
    result = json.loads(json.dumps(tools))
    for tool in result:
        if tool["name"] not in {"customer360_customers_get", "customer360_calls_get", "customer360_query"}:
            continue
        tool["inputSchema"]["properties"]["output"] = {
            "type": "string", "enum": ["auto", "file"], "default": "auto",
            "description": "auto returns small results inline and complete large results in workspace JSONL; file always saves records."
        }
        tool["description"] += " Large results are complete workspace files; use code to inspect them."
        if tool["name"] == "customer360_query":
            tool["inputSchema"]["properties"]["all_pages"] = {
                "type": "boolean", "default": False,
                "description": "Export every remaining matching row/group to one JSONL file. page_size is batch size, NOT a top-N limit. Leave false for top-N results."
            }
    return result

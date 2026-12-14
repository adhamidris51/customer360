"""API-owned immutable evidence, never an agent-writable workspace.

The database holds references, not another copy of large JSON bodies. No automatic
deletion or retention policy is applied. Keep this volume with database backups.
"""
from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from pathlib import Path
from fastapi.encoders import jsonable_encoder

INLINE_BYTES = 128_000


class EvidenceWriter:
    def __init__(self, root: Path, format: str):
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.root, self.format = root, format
        descriptor, name = tempfile.mkstemp(prefix=".writing-", dir=root)
        self.path = Path(name)
        self.stream = os.fdopen(descriptor, "wb")
        self.digest = hashlib.sha256()
        self.size = 0

    def write(self, value: bytes) -> None:
        self.stream.write(value)
        self.digest.update(value)
        self.size += len(value)

    def finish(self) -> dict:
        self.stream.flush()
        os.fsync(self.stream.fileno())
        self.stream.close()
        digest = self.digest.hexdigest()
        destination = self.root / digest
        os.chmod(self.path, 0o400)
        try:
            os.link(self.path, destination)
        except FileExistsError:
            if destination.is_symlink() or destination.stat().st_size != self.size:
                raise RuntimeError("Evidence identity collision")
        self.path.unlink()
        descriptor = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)
        return {"_customer360_evidence": 1, "sha256": digest, "bytes": self.size,
                "format": self.format}

    def abort(self) -> None:
        if not self.stream.closed:
            self.stream.close()
        self.path.unlink(missing_ok=True)


class EvidenceStore:
    def __init__(self, root: str | Path):
        self.root = Path(root)

    def writer(self, format: str = "json") -> EvidenceWriter:
        return EvidenceWriter(self.root, format)

    def preserve(self, value: object) -> object:
        writer = self.writer()
        try:
            for part in json.JSONEncoder(ensure_ascii=False, allow_nan=False,
                                         separators=(",", ":"), default=jsonable_encoder).iterencode(value):
                writer.write(part.encode("utf-8"))
            if writer.size <= INLINE_BYTES:
                writer.stream.flush()
                normalized = json.loads(writer.path.read_bytes())
                writer.abort()
                return normalized
            return writer.finish()
        finally:
            writer.abort()

    def resolve(self, reference: dict) -> Path:
        digest = str(reference.get("sha256", ""))
        if reference.get("_customer360_evidence") != 1 or not re.fullmatch(r"[a-f0-9]{64}", digest):
            raise ValueError("Invalid evidence reference")
        path = self.root / digest
        if path.is_symlink() or not path.is_file() or path.stat().st_size != reference.get("bytes"):
            raise FileNotFoundError("Preserved evidence is unavailable or inconsistent")
        with path.open('rb') as stream:
            if hashlib.file_digest(stream,'sha256').hexdigest() != digest:
                raise FileNotFoundError("Preserved evidence checksum does not match")
        return path

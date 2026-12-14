"""Durable file spool for asynchronous delivery to the existing MySQL trace API."""
from __future__ import annotations

import json
import os
import sqlite3
import fcntl
from pathlib import Path


class TraceSpool:
    def __init__(self, root: Path):
        self.root = root
        root.mkdir(parents=True, exist_ok=True, mode=0o700)
        self.counter = root / "sequence"
        self.sequence = int(self.counter.read_text()) if self.counter.exists() else 0
        self.sequence = max([self.sequence, *(int(p.stem) for p in root.glob("*.json"))])

    def _write(self, path: Path, content: str):
        temporary = path.with_suffix(path.suffix + ".pending")
        descriptor = os.open(temporary, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
        with os.fdopen(descriptor, "w") as stream:
            stream.write(content)
            stream.flush()
            os.fsync(stream.fileno())
        os.replace(temporary, path)
        self._sync_directory()

    def _sync_directory(self):
        descriptor = os.open(self.root, os.O_RDONLY | os.O_DIRECTORY)
        try:
            os.fsync(descriptor)
        finally:
            os.close(descriptor)

    def append(self, audit_id: str, event: str):
        with (self.root / "writer.lock").open("a") as lock:
            fcntl.flock(lock, fcntl.LOCK_EX)
            self.sequence = max(self.sequence, int(self.counter.read_text()) if self.counter.exists() else 0) + 1
            self._write(self.counter, str(self.sequence))
            self._write(self.root / f"{self.sequence:020d}.json", json.dumps([audit_id,event]))

    def rows(self, limit=100):
        paths = sorted(self.root.glob("*.json"))[:limit]
        rows = []
        for path in paths:
            try:
                rows.append((int(path.stem), *json.loads(path.read_text())))
            except FileNotFoundError:
                # Another uploader may have received acknowledgement already.
                continue
        return rows

    def acknowledge(self, identifiers):
        for sequence in identifiers:
            (self.root / f"{sequence:020d}.json").unlink(missing_ok=True)
        self._sync_directory()

    def import_sqlite(self, source_path: Path):
        """Explicit offline migration; source is retained and never rewritten."""
        marker = self.root / "sqlite-import-complete"
        if marker.exists():
            return
        source = sqlite3.connect(source_path.resolve().as_uri() + "?mode=ro", uri=True)
        try:
            source.execute("BEGIN")
            for sequence, audit, event in source.execute(
                    "SELECT sequence_no,audit_turn_id,event FROM trace_outbox ORDER BY sequence_no"):
                path = self.root / f"{sequence:020d}.json"
                content = json.dumps([audit,event])
                if path.exists() and path.read_text() != content:
                    raise ValueError("Trace spool has conflicting state; use an empty destination")
                self._write(path, content)
                self.sequence = max(self.sequence, sequence)
            high = source.execute("SELECT seq FROM sqlite_sequence WHERE name='trace_outbox'").fetchone()
            if high:
                self.sequence = max(self.sequence, high[0])
            self._write(self.counter, str(self.sequence))
            self._write(marker, "complete\n")
        finally:
            source.close()

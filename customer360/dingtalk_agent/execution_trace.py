"""Read only observable code-execution items from Codex's per-thread rollout.

The installed app-server emits raw items for new threads but not resumed ones.
Using the rollout for both avoids a different debugger after a worker restart.
Never import reasoning, messages, credentials, or arbitrary raw metadata.
"""
from __future__ import annotations

import json
from pathlib import Path


class ExecutionTrace:
    def __init__(self, path: Path):
        self.path = path
        self.offset = path.stat().st_size if path.exists() else 0
        self.turn_id: str | None = None

    def read(self) -> list[dict]:
        events = []
        if self.path.stat().st_size < self.offset:
            raise OSError("Codex rollout was truncated during capture")
        with self.path.open("rb") as handle:
            handle.seek(self.offset)
            while line := handle.readline():
                if not line.endswith(b"\n"):
                    break  # Retry an incomplete write on the next poll.
                self.offset = handle.tell()
                record = json.loads(line)
                payload = record.get("payload", {})
                if record.get("type") == "turn_context":
                    self.turn_id = payload.get("turn_id")
                if record.get("type") != "response_item":
                    continue
                if payload.get("type") not in {"custom_tool_call", "custom_tool_call_output"}:
                    continue
                item = {key: payload[key] for key in (
                    "type", "id", "call_id", "name", "status", "input", "output"
                ) if key in payload}
                events.append({"turnId": self.turn_id, "item": item,
                               "recorded_at": record.get("timestamp"),
                               "source": "codex_rollout"})
        return events

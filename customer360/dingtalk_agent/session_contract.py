"""Compatibility of persisted Codex tools with the current worker contract."""
from __future__ import annotations

import hashlib
import json
from collections.abc import Mapping, Sequence


# Bump for incompatible handler semantics that do not change a tool definition.
# Ordinary source edits, deployments, and published skill edits do not need a bump.
SESSION_CONTRACT_VERSION = 2
CUSTOMER360_TOOL_NAMESPACE = "customer360"

COMPATIBLE_PREDECESSORS = set()

def compatible_contract(saved: str | None, current: str) -> bool:
    return saved == current or (saved, current) in COMPATIBLE_PREDECESSORS


def direct_tool_contract(
    tools: Sequence[Mapping[str, object]], *, namespace: str = CUSTOMER360_TOOL_NAMESPACE,
) -> list[dict[str, object]]:
    """Wrap service definitions; the worker separately configures code-mode exposure."""
    return [{
        "type": "namespace",
        "name": namespace,
        "description": "Authorized Customer360 customer, call, query, and employee memory tools.",
        "tools": sorted(
            ({**tool, "type": "function"} for tool in tools),
            key=lambda tool: str(tool.get("name") or ""),
        ),
    }]


def tool_contract_hash(tools: Sequence[Mapping[str, object]]) -> str:
    """Ignore tool-list/object-key order; retain schemas and model-facing guidance."""
    definitions = sorted(
        (dict(tool) for tool in tools),
        key=lambda tool: (str(tool.get("namespace") or ""), str(tool.get("name") or "")),
    )
    payload = json.dumps(
        {"version": SESSION_CONTRACT_VERSION, "tools": definitions},
        sort_keys=True, ensure_ascii=False, separators=(",", ":"), allow_nan=False,
    )
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()

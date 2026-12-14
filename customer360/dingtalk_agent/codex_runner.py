from __future__ import annotations

import os
from pathlib import Path

from .intelligence_client import RetrievalAccess


class CodexRunError(RuntimeError):
    def __init__(self, message: str, *, code: str | None = None) -> None:
        super().__init__(message)
        self.code = code


class CodexRunner:
    """Configuration and instructions for the persistent Codex app-server."""

    def __init__(
        self,
        *,
        runtime_dir: Path,
        model: str | None = None,
        operations_chat_model: str | None = None,
        operations_chat_principal_ids: tuple[str, ...] = (),
        automation_model_overrides: dict[str, str] | None = None,
        reasoning_effort: str = "medium",
        sandbox: str = "workspace-write",
    ) -> None:
        self.runtime_dir = runtime_dir
        self.model = model
        self.operations_chat_model = operations_chat_model
        self.operations_chat_principal_ids = frozenset(operations_chat_principal_ids)
        self.automation_model_overrides = dict(automation_model_overrides or {})
        self.reasoning_effort = reasoning_effort
        self.sandbox = sandbox

    def model_for_turn(self, access: RetrievalAccess | None, *, direct_chat: bool) -> str | None:
        if access is not None and access.role == "automation" and access.workflow_id:
            return self.automation_model_overrides.get(access.workflow_id, self.model)
        if (direct_chat and access is not None and access.principal_id in self.operations_chat_principal_ids
                and access.workflow_id is None and self.operations_chat_model):
            return self.operations_chat_model
        return self.model

    def app_server_instructions(self, **_unused: object) -> str:
        return self.intelligence_app_server_instructions()

    def intelligence_app_server_instructions(
        self, *, requester: RetrievalAccess | None = None
    ) -> str:
        external = os.environ.get("CUSTOMER360_PROMPT_FILE")
        return Path(external).read_text(encoding="utf-8") if external else ""

    @staticmethod
    def turn_prompt(
        *, request: str, prefetched_evidence: object | None = None
    ) -> str:
        del prefetched_evidence
        return request

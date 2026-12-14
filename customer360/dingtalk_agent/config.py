from __future__ import annotations

import json
import os
import shlex
from dataclasses import dataclass, field
from pathlib import Path


@dataclass(frozen=True)
class AgentSettings:
    group_ids: tuple[str, ...]
    state_path: Path
    runtime_dir: Path
    triggers: tuple[str, ...]
    codex_command: tuple[str, ...]
    codex_request_timeout_seconds: int
    model: str | None = None
    automation_model_overrides: dict[str, str] = field(default_factory=dict)
    operations_chat_model: str | None = None
    operations_chat_principal_ids: tuple[str, ...] = ()
    reasoning_effort: str = "medium"
    dingtalk_app_key: str | None = None
    dingtalk_app_secret: str | None = None
    dingtalk_robot_code: str | None = None
    session_ttl_seconds: int = 0
    user_rate_limit_per_minute: int = 5
    card_template_id: str = ""
    intelligence_api_url: str | None = None
    intelligence_service_token: str | None = None
    dingtalk_corp_id: str | None = None
    access_url: str | None = None
    support_contact_name: str = "Support"
    support_contact_url: str | None = None
    access_notifications_enabled: bool = False
    access_notification_min_id: int = 1
    access_notification_poll_seconds: int = 5
    intelligence_query_timeout_seconds: int = 180

    @property
    def group_id(self) -> str:
        """Primary group kept for the legacy single-group event consumer."""
        return self.group_ids[0]

    @classmethod
    def from_env(cls) -> "AgentSettings":
        settings = cls(
            support_contact_name=(os.environ.get("CUSTOMER360_SUPPORT_CONTACT_NAME") or "Support").strip(),
            support_contact_url=os.environ.get("CUSTOMER360_SUPPORT_CONTACT_URL", "").strip() or None,
            group_ids=_group_ids(),
            state_path=Path(
                os.environ.get(
                    "CUSTOMER360_AGENT_STATE_PATH",
                    "/var/lib/customer360-agent/state/events.sqlite3",
                )
            ),
            runtime_dir=Path(
                os.environ.get("CUSTOMER360_AGENT_RUNTIME_DIR", "/var/lib/customer360-agent/runtime")
            ),
            triggers=tuple(
                item.strip().casefold()
                for item in os.environ.get(
                    "CUSTOMER360_AGENT_TRIGGERS", "customer360"
                ).split(",")
                if item.strip()
            ),
            codex_command=tuple(
                shlex.split(os.environ.get("CUSTOMER360_CODEX_COMMAND", "codex"))
            ),
            codex_request_timeout_seconds=int(
                os.environ.get("CUSTOMER360_CODEX_REQUEST_TIMEOUT_SECONDS", "60")
            ),
            intelligence_query_timeout_seconds=int(
                os.environ.get("CUSTOMER360_INTELLIGENCE_QUERY_TIMEOUT_SECONDS", "180")
            ),
            model=(os.environ.get("CUSTOMER360_CODEX_MODEL") or "").strip() or None,
            automation_model_overrides=_automation_model_overrides(),
            operations_chat_model=(os.environ.get("CUSTOMER360_OPERATIONS_CHAT_MODEL") or "").strip() or None,
            operations_chat_principal_ids=tuple(x.strip() for x in os.environ.get("CUSTOMER360_OPERATIONS_CHAT_PRINCIPAL_IDS", "").split(",") if x.strip()),
            reasoning_effort=(os.environ.get("CUSTOMER360_CODEX_REASONING_EFFORT") or "medium").strip() or "medium",
            dingtalk_app_key=(
                os.environ.get("CUSTOMER360_DINGTALK_APP_KEY") or ""
            ).strip() or None,
            dingtalk_app_secret=(
                os.environ.get("CUSTOMER360_DINGTALK_APP_SECRET") or ""
            ).strip() or None,
            dingtalk_robot_code=(
                os.environ.get("CUSTOMER360_DINGTALK_ROBOT_CODE") or ""
            ).strip() or None,
            session_ttl_seconds=int(
                os.environ.get("CUSTOMER360_SESSION_TTL_SECONDS", "0")
            ),
            user_rate_limit_per_minute=int(
                os.environ.get("CUSTOMER360_USER_RATE_LIMIT_PER_MINUTE", "5")
            ),
            card_template_id=os.environ.get("CUSTOMER360_CARD_TEMPLATE_ID","").strip(),
            intelligence_api_url=(
                os.environ.get("CUSTOMER360_INTELLIGENCE_API_URL") or ""
            ).strip()
            or None,
            intelligence_service_token=(
                os.environ.get("CUSTOMER360_INTELLIGENCE_SERVICE_TOKEN") or ""
            ).strip()
            or None,
            dingtalk_corp_id=(
                os.environ.get("CUSTOMER360_DINGTALK_CORP_ID") or ""
            ).strip()
            or None,
            access_url=(os.environ.get("CUSTOMER360_ACCESS_URL") or "").strip()
            or None,
            access_notifications_enabled=_boolean(
                os.environ.get("CUSTOMER360_ACCESS_NOTIFICATIONS_ENABLED", "false")
            ),
            access_notification_min_id=int(
                os.environ.get("CUSTOMER360_ACCESS_NOTIFICATION_MIN_ID", "1")
            ),
            access_notification_poll_seconds=int(
                os.environ.get("CUSTOMER360_ACCESS_NOTIFICATION_POLL_SECONDS", "5")
            ),
        )
        if not settings.card_template_id:
            raise ValueError("CUSTOMER360_CARD_TEMPLATE_ID is required")
        if not settings.triggers:
            raise ValueError("At least one trigger keyword is required.")
        if not settings.codex_command:
            raise ValueError("The Codex command must not be empty.")
        if not settings.dingtalk_app_key or not settings.dingtalk_app_secret:
            raise ValueError("DingTalk app key and app secret are required.")
        if settings.access_notifications_enabled and not settings.dingtalk_robot_code:
            raise ValueError(
                "DingTalk robot code is required when access notifications are enabled."
            )
        if not 5 <= settings.codex_request_timeout_seconds <= 600:
            raise ValueError("Codex request timeout must be between 5 and 600 seconds.")
        if not 1 <= settings.intelligence_query_timeout_seconds <= 600:
            raise ValueError("Intelligence query timeout must be between 1 and 600 seconds.")
        if settings.session_ttl_seconds != 0 and not 60 <= settings.session_ttl_seconds <= 24 * 60 * 60:
            raise ValueError("Session TTL must be 0 (no expiry) or between 60 and 86400 seconds.")
        if not 1 <= settings.user_rate_limit_per_minute <= 120:
            raise ValueError("User rate limit must be between 1 and 120 per minute.")
        if settings.access_notification_min_id < 1:
            raise ValueError("Notification minimum ID must be positive.")
        if not 2 <= settings.access_notification_poll_seconds <= 300:
            raise ValueError(
                "Notification poll interval must be between 2 and 300 seconds."
            )
        return settings


def _automation_model_overrides() -> dict[str, str]:
    """Deployment-owned automation IDs, never names or model-authored arguments."""
    value = json.loads(os.environ.get("CUSTOMER360_AUTOMATION_MODEL_OVERRIDES", "").strip() or "{}")
    if not isinstance(value, dict) or any(
        not isinstance(key, str) or not key.strip()
        or not isinstance(model, str) or not model.strip()
        for key, model in value.items()
    ):
        raise ValueError("CUSTOMER360_AUTOMATION_MODEL_OVERRIDES must map automation IDs to model names.")
    return {key.strip(): model.strip() for key, model in value.items()}


def _group_ids() -> tuple[str, ...]:
    raw = os.environ.get("CUSTOMER360_AGENT_GROUP_IDS", "").strip()
    if not raw:
        raw = os.environ.get("CUSTOMER360_AGENT_GROUP_ID", "")
    values = tuple(dict.fromkeys(item.strip() for item in raw.split(",") if item.strip()))
    return values


def _boolean(value: str) -> bool:
    normalized = str(value).strip().casefold()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError(f"Invalid boolean value: {value!r}")

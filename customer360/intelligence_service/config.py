from __future__ import annotations

import os
from dataclasses import dataclass, field


@dataclass(frozen=True)
class IntelligenceServiceSettings:
    database_url: str
    service_token: str
    pool_min_size: int = 1
    pool_max_size: int = 10
    session_ttl_seconds: int = 900
    query_default_page_size: int = 250
    query_max_page_size: int = 2_000
    access_ui_test_mode: bool = False
    access_ui_session_ttl_seconds: int = 3_600
    dingtalk_sso_enabled: bool = False
    dingtalk_corp_id: str | None = None
    dingtalk_app_key: str | None = None
    dingtalk_app_secret: str | None = None
    evidence_directory: str | None = None
    jev_api_key: str | None = field(default=None, repr=False)
    detail_views_base_url: str | None = None
    card_bank_template_id: str | None = None

    @classmethod
    def from_env(cls) -> "IntelligenceServiceSettings":
        value = cls(
            database_url=_required("CUSTOMER360_DATABASE_URL"),
            service_token=_required("CUSTOMER360_API_SERVICE_TOKEN"),
            pool_min_size=int(os.environ.get("CUSTOMER360_DB_POOL_MIN_SIZE", "1")),
            pool_max_size=int(os.environ.get("CUSTOMER360_DB_POOL_MAX_SIZE", "10")),
            session_ttl_seconds=int(
                os.environ.get("CUSTOMER360_RETRIEVAL_SESSION_TTL_SECONDS", "900")
            ),
            query_default_page_size=int(
                os.environ.get("CUSTOMER360_QUERY_DEFAULT_PAGE_SIZE", "250")
            ),
            query_max_page_size=int(
                os.environ.get("CUSTOMER360_QUERY_MAX_PAGE_SIZE", "2000")
            ),
            access_ui_test_mode=_boolean(
                os.environ.get("CUSTOMER360_ACCESS_UI_TEST_MODE", "false")
            ),
            access_ui_session_ttl_seconds=int(
                os.environ.get("CUSTOMER360_ACCESS_UI_SESSION_TTL_SECONDS", "3600")
            ),
            dingtalk_sso_enabled=_boolean(
                os.environ.get("CUSTOMER360_DINGTALK_SSO_ENABLED", "false")
            ),
            dingtalk_corp_id=(
                os.environ.get("CUSTOMER360_DINGTALK_CORP_ID", "").strip() or None
            ),
            dingtalk_app_key=(
                os.environ.get("CUSTOMER360_DINGTALK_APP_KEY", "").strip() or None
            ),
            dingtalk_app_secret=(
                os.environ.get("CUSTOMER360_DINGTALK_APP_SECRET", "").strip() or None
            ),
            evidence_directory=os.environ.get("CUSTOMER360_EVIDENCE_DIRECTORY", "/var/lib/customer360-evidence").strip() or None,
            jev_api_key=os.environ.get("CUSTOMER360_JEV_API_KEY", "").strip() or None,
            detail_views_base_url=os.environ.get("CUSTOMER360_DETAIL_VIEWS_BASE_URL", "").strip() or None,
            card_bank_template_id=os.environ.get("CUSTOMER360_CARD_BANK_TEMPLATE_ID", "").strip() or None,
        )
        value.validate()
        return value

    def validate(self) -> None:
        if self.detail_views_base_url:
            from .detail_views import validate_base_url
            validate_base_url(self.detail_views_base_url)
        if len(self.service_token) < 32:
            raise ValueError("CUSTOMER360_API_SERVICE_TOKEN must be at least 32 characters.")
        if self.pool_min_size < 0:
            raise ValueError("Database pool minimum size must not be negative.")
        if self.pool_max_size < max(1, self.pool_min_size):
            raise ValueError("Database pool maximum size is smaller than its minimum.")
        if not 60 <= self.session_ttl_seconds <= 24 * 60 * 60:
            raise ValueError("Retrieval session TTL must be between 60 and 86400 seconds.")
        if not 1 <= self.query_default_page_size <= self.query_max_page_size:
            raise ValueError("The default query page size must fit inside the maximum.")
        if not 1 <= self.query_max_page_size <= 20_000:
            raise ValueError("The maximum query page size must be between 1 and 20000.")
        if not 300 <= self.access_ui_session_ttl_seconds <= 24 * 60 * 60:
            raise ValueError(
                "The access UI session TTL must be between 300 and 86400 seconds."
            )
        if self.dingtalk_sso_enabled and not all(
            (self.dingtalk_corp_id, self.dingtalk_app_key, self.dingtalk_app_secret)
        ):
            raise ValueError(
                "DingTalk SSO requires corp ID, app key, and app secret."
            )


def _required(name: str) -> str:
    value = os.environ.get(name, "").strip()
    if not value:
        raise RuntimeError(f"Required environment variable is missing: {name}")
    return value


def _boolean(value: str) -> bool:
    normalized = str(value).strip().casefold()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off", ""}:
        return False
    raise ValueError(f"Invalid boolean value: {value!r}")

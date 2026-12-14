from __future__ import annotations

from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator, model_validator


EntityType = Literal["customers", "calls", "events"]
CallContent = Literal["transcript"]
FilterOperator = Literal[
    "eq", "ne", "lt", "lte", "gt", "gte", "in", "contains", "is_null"
]
SortDirection = Literal["asc", "desc"]
MetricFunction = Literal["count", "count_distinct", "sum", "avg", "min", "max"]


class StrictModel(BaseModel):
    model_config = ConfigDict(extra="forbid")


def valid_record_id(value: str) -> bool:
    """The one Record ID format rule, shared by every entry point."""
    return value.isdigit() and 5 <= len(value) <= 20


class FilterCondition(StrictModel):
    field: str = Field(min_length=1, max_length=100)
    operator: FilterOperator
    value: Any = None

    @model_validator(mode="after")
    def validate_value(self) -> "FilterCondition":
        if self.operator == "is_null":
            if self.value not in (None, True, False):
                raise ValueError("is_null accepts only true, false, or null")
        elif self.value is None:
            raise ValueError(f"{self.operator} requires a value")
        if self.operator == "in" and (
            not isinstance(self.value, list) or not self.value
        ):
            raise ValueError("in requires a non-empty JSON array")
        return self


class Timeframe(StrictModel):
    field: str = Field(min_length=1, max_length=100)
    start: date | datetime | None = None
    end: date | datetime | None = None

    @model_validator(mode="after")
    def validate_range(self) -> "Timeframe":
        if self.start is None and self.end is None:
            raise ValueError("timeframe requires start, end, or both")
        if self.start is not None and self.end is not None:
            if str(self.start) > str(self.end):
                raise ValueError("timeframe start must not be after end")
        return self


class SortSpec(StrictModel):
    field: str = Field(min_length=1, max_length=100)
    direction: SortDirection = "asc"


class MetricSpec(StrictModel):
    function: MetricFunction
    field: str | None = Field(default=None, max_length=100)
    alias: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,62}$")

    @model_validator(mode="after")
    def validate_field(self) -> "MetricSpec":
        if self.function != "count" and not self.field:
            raise ValueError(f"{self.function} requires a field")
        return self


class QueryRequest(StrictModel):
    entity: EntityType
    fields: list[str] = Field(default_factory=list, max_length=80)
    filters: list[FilterCondition] = Field(default_factory=list, max_length=50)
    timeframe: Timeframe | None = None
    metrics: list[MetricSpec] = Field(default_factory=list, max_length=20)
    group_by: list[str] = Field(default_factory=list, max_length=10)
    sort: list[SortSpec] = Field(default_factory=list, max_length=10)
    page_size: int | None = Field(default=None, ge=1)
    cursor: str | None = Field(default=None, max_length=4_096)

    @field_validator("fields", "group_by")
    @classmethod
    def unique_fields(cls, value: list[str]) -> list[str]:
        if len(value) != len(set(value)):
            raise ValueError("field names must not be duplicated")
        return value

    @field_validator("sort")
    @classmethod
    def unique_sort_fields(cls, value: list[SortSpec]) -> list[SortSpec]:
        keys = [item.field for item in value]
        if len(keys) != len(set(keys)):
            raise ValueError("sort fields must not be duplicated")
        return value


class CustomersGetRequest(StrictModel):
    customer_ids: list[str] = Field(min_length=1, max_length=1)

    @field_validator("customer_ids")
    @classmethod
    def valid_customer_ids(cls, values: list[str]) -> list[str]:
        normalized = [str(value).strip() for value in values]
        invalid = [value for value in normalized if not valid_record_id(value)]
        if invalid:
            raise ValueError("customer_ids must contain exact numeric Record IDs")
        return normalized


class CallsGetRequest(StrictModel):
    call_ids: list[str] = Field(min_length=1, max_length=1)
    include: list[CallContent] = Field(
        default_factory=lambda: ["transcript"]
    )

    @field_validator("call_ids")
    @classmethod
    def valid_call_ids(cls, values: list[str]) -> list[str]:
        normalized = [str(value).strip() for value in values]
        if any(not value or len(value) > 255 for value in normalized):
            raise ValueError("call_ids must contain non-empty Call IDs")
        return normalized

    @field_validator("include")
    @classmethod
    def unique_content(cls, values: list[CallContent]) -> list[CallContent]:
        if len(values) != len(set(values)):
            raise ValueError("include values must not be duplicated")
        return values


class MemoryGetRequest(StrictModel):
    paths: list[str] = Field(default_factory=list)

    @field_validator("paths")
    @classmethod
    def valid_paths(cls, values: list[str]) -> list[str]:
        normalized = [_memory_path(value) for value in values]
        if len(normalized) != len(set(normalized)):
            raise ValueError("memory paths must not contain duplicates")
        return normalized


class MemoryDocumentPut(StrictModel):
    path: str
    content: str = Field(max_length=1_000_000)
    expected_revision: int | None = Field(default=None, ge=1)

    @field_validator("path")
    @classmethod
    def valid_path(cls, value: str) -> str:
        return _memory_path(value)


class MemoryPutRequest(StrictModel):
    documents: list[MemoryDocumentPut] = Field(min_length=1, max_length=50)

    @field_validator("documents")
    @classmethod
    def unique_paths(
        cls, values: list[MemoryDocumentPut]
    ) -> list[MemoryDocumentPut]:
        paths = [item.path for item in values]
        if len(paths) != len(set(paths)):
            raise ValueError("memory documents must not contain duplicate paths")
        return values


class RetrievalSessionRequest(StrictModel):
    principal_id: str = Field(min_length=1, max_length=255)
    ttl_seconds: int | None = Field(default=None, ge=60, le=86_400)


def _memory_path(value: str) -> str:
    text = str(value or "").strip().replace("\\", "/")
    if not text or len(text) > 240 or text.startswith("/") or "//" in text:
        raise ValueError("memory path must be a relative path of at most 240 characters")
    parts = text.split("/")
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("memory path contains an unsafe segment")
    if any(any(ord(character) < 32 for character in part) for part in parts):
        raise ValueError("memory path contains a control character")
    return text


class PrincipalUpsert(StrictModel):
    principal_id: str = Field(min_length=1, max_length=255)
    display_name: str | None = Field(default=None, max_length=255)
    role: str = Field(min_length=1, max_length=64)
    permissions: list[str] = Field(default_factory=list, max_length=50)
    scopes: list[dict[str, str]] = Field(default_factory=list, max_length=100)
    active: bool = True
    access_expires_at: datetime | None = None


class DingTalkIdentity(StrictModel):
    corp_id: str = Field(min_length=1, max_length=255)
    staff_id: str = Field(min_length=1, max_length=255)
    display_name: str | None = Field(default=None, max_length=255)


class AccessResolveRequest(DingTalkIdentity):
    pass


class AccessRequestCreate(DingTalkIdentity):
    requested_role: Literal[
        "agent", "team_leader", "sales_manager", "operations", "other"
    ]
    department: Literal["primary", "secondary"]
    region: str | None = Field(default=None, max_length=16)
    crm_username: str | None = Field(default=None, max_length=255)
    custom_role: str | None = Field(default=None, max_length=255)
    access_reason: str | None = Field(default=None, max_length=1_000)


class AccessUiRequest(StrictModel):
    requested_role: Literal[
        "agent", "team_leader", "sales_manager", "operations", "other"
    ]
    department: Literal["primary", "secondary"]
    region: str | None = Field(default=None, max_length=16)
    crm_username: str | None = Field(default=None, max_length=255)
    custom_role: str | None = Field(default=None, max_length=255)
    access_reason: str | None = Field(default=None, max_length=1_000)


class AccessUiCrmHandler(StrictModel):
    crm_username: str = Field(min_length=1, max_length=255)


class AccessUiDecision(StrictModel):
    decision: Literal["approve", "reject"]
    note: str | None = Field(default=None, max_length=1_000)
    approved_role: Literal[
        "agent", "team_leader", "sales_manager", "operations", "other"
    ] | None = None
    scope_kind: Literal["agent", "team", "all"] | None = None
    team_names: list[str] = Field(default_factory=list, max_length=50)


class DingTalkAuthCode(StrictModel):
    code: str = Field(min_length=1, max_length=2_048)


class AccessRequestDecision(StrictModel):
    actor_principal_id: str = Field(min_length=1, max_length=255)
    decision: Literal["approve", "reject"]
    note: str | None = Field(default=None, max_length=1_000)
    action_url: str | None = Field(default=None, max_length=2_048)
    approved_role: Literal[
        "agent", "team_leader", "sales_manager", "operations", "other"
    ] | None = None
    scope_kind: Literal["agent", "team", "all"] | None = None
    team_names: list[str] = Field(default_factory=list, max_length=50)


class DirectAccessSubject(DingTalkIdentity):
    role: Literal[
        "agent",
        "team_leader",
        "sales_manager",
        "operations",
        "other",
        "qa",
        "manager",
        "stakeholder",
        "strategy_admin",
        "admin",
    ]
    crm_username: str | None = Field(default=None, max_length=255)
    permissions: list[str] = Field(default_factory=list, max_length=50)
    scopes: list[dict[str, str]] = Field(default_factory=list, max_length=100)
    active: bool = True
    chat_enabled: bool | None = None
    access_expires_at: datetime | None = None


class DirectAccessGrant(StrictModel):
    actor_principal_id: str = Field(min_length=1, max_length=255)
    subjects: list[DirectAccessSubject] = Field(min_length=1, max_length=30)
    action_url: str | None = Field(default=None, max_length=2_048)
    notify: bool = True


class PrincipalStatusUpdate(StrictModel):
    actor_principal_id: str = Field(min_length=1, max_length=255)
    active: bool
    access_expires_at: datetime | None = None
    note: str | None = Field(default=None, max_length=1_000)


class NotificationDelivery(StrictModel):
    delivered: bool = True
    error: str | None = Field(default=None, max_length=2_000)


class RuntimeAssetRevisionCreate(StrictModel):
    expected_revision_id: str | None = Field(default=None, max_length=255)
    asset_type: Literal["instruction", "skill"]
    display_name: str = Field(min_length=1, max_length=255)
    content: str = Field(min_length=1, max_length=1_000_000)


class RuntimeAssetPublish(StrictModel):
    revision_id: str = Field(min_length=1, max_length=255)
    enabled: bool = True


class BotUsageTurnStart(StrictModel):
    audit_turn_id: str = Field(min_length=1, max_length=255)
    principal_id: str = Field(min_length=1, max_length=255)
    corp_id: str = Field(min_length=1, max_length=255)
    staff_id: str = Field(min_length=1, max_length=255)
    display_name: str | None = Field(default=None, max_length=255)
    role: str | None = Field(default=None, max_length=64)
    conversation_type: Literal["direct", "group", "other"]
    conversation_id: str = Field(min_length=1, max_length=2_048)
    source_message_id: str = Field(min_length=1, max_length=2_048)
    message_text: str = Field(max_length=200_000)
    access_status: str = Field(min_length=1, max_length=64)


class BotUsageMessageCreate(StrictModel):
    source_message_id: str = Field(min_length=1, max_length=2_048)
    message_text: str = Field(max_length=200_000)
    is_steered: bool = True


class BotRuntimeEvent(StrictModel):
    event_id: str = Field(pattern=r"^[a-f0-9]{32}$")
    sequence_no: int = Field(ge=1)
    kind: str = Field(min_length=1, max_length=255)
    occurred_at: datetime
    payload: dict[str, object]


class BotRuntimeEvents(StrictModel):
    events: list[BotRuntimeEvent] = Field(min_length=1, max_length=100)


class BotUsageRuntimeUpdate(StrictModel):
    model: str | None = Field(default=None, max_length=255)
    codex_thread_id: str | None = Field(default=None, max_length=255)
    codex_turn_id: str | None = Field(default=None, max_length=255)


class BotUsageTurnComplete(StrictModel):
    status: Literal[
        "completed", "failed", "rate_limited", "reset", "resolved"
    ]
    response_title: str | None = Field(default=None, max_length=1_000)
    response_text: str | None = Field(default=None, max_length=500_000)
    error_code: str | None = Field(default=None, max_length=255)
    error_text: str | None = Field(default=None, max_length=10_000)
    first_response_ms: int | None = Field(default=None, ge=0)
    total_latency_ms: int | None = Field(default=None, ge=0)
    input_tokens: int | None = Field(default=None, ge=0)
    cached_input_tokens: int | None = Field(default=None, ge=0)
    output_tokens: int | None = Field(default=None, ge=0)
    reasoning_output_tokens: int | None = Field(default=None, ge=0)
    total_tokens: int | None = Field(default=None, ge=0)


class GroupAccessResolve(StrictModel):
    corp_id: str = Field(min_length=1, max_length=255)
    conversation_id: str = Field(min_length=1, max_length=255)

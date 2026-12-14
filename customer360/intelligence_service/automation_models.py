"""User-editable automation definitions; no built-in business scoring rules."""

from __future__ import annotations

import re
from typing import Literal
from datetime import datetime
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

from pydantic import Field, field_validator, model_validator

from .models import StrictModel
from .detail_packages import DetailPanel, validate_panels


class AutomationDestination(StrictModel):
    kind: Literal["employee", "group"]
    id: str = Field(min_length=1, max_length=255)


class AutomationDefinition(StrictModel):
    name: str = Field(min_length=1, max_length=255)
    instructions: str = Field(min_length=1, max_length=100_000)
    session_mode: Literal["per_run", "fixed"] = Field(default="per_run", description="New conversation per run, or reuse one conversation for this automation. Changes apply to future runs; retries retain their existing session.")
    session_source_run_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$", description="Fixed mode only: adopt the exact session of this automation's selected historical run (from tasks get). Null uses its default fixed session, created on first use. Omission preserves an existing choice when editing. Never select another automation's session.")
    delivery_route: Literal["default","alternate"] | None = None
    source_automation_ids: list[str] = Field(default_factory=list, max_length=20, description="Explicit read-only connections to accessible automations. Runs use source_deliveries to read their delivered packages; this does not share workspaces or trigger source runs.")
    # Task runs may publish saved findings to one approved AI Table target.
    table_target_id: str | None = Field(default=None, min_length=1, max_length=128)
    skill_ids: list[str] = Field(default_factory=list)
    start_at: datetime | None = None
    trigger: Literal["manual", "data_update", "cron"] = "manual"
    after_automation_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$",
        description="Data-update trigger only: wait for this accessible automation to complete for the same publication. Does not connect or share its reports.")
    required_publication_kind: str | None = Field(default=None, pattern=r"^[a-z][a-z0-9_]{0,99}$",
        description="Data-update trigger only: wait for a succeeded supplementary publication of this kind explicitly linked to the triggering base publication.")
    data_update_source: Literal["all", "call_transcripts"] = Field(default="all", description="For data_update: all publications, or only newly available/changed call transcripts. This controls wake-up, not analysis scope.")
    data_window: Literal["since_last_run", "latest_transcript_publication"] = Field(default="since_last_run", description="Use the existing task cursor, or only the latest published transcript changes. Latest-transcript mode supplies one since_at/through_at window for calls.transcript_updated_at, independent of paused/missed runs.")
    cron: str | None = None
    timezone: str = "UTC"
    max_workers: int = Field(default=1, ge=1)
    memory_warning_percent: int = Field(default=85, ge=1, le=100)
    destinations: list[AutomationDestination] = Field(default_factory=list)
    delivery: Literal["review", "automatic"] = "review"
    preview_before_run: bool = False
    enabled: bool = False
    expected_revision: int = Field(default=0, ge=0)

    @field_validator("timezone")
    @classmethod
    def timezone_exists(cls, value):
        try:
            ZoneInfo(value)
        except (ValueError, ZoneInfoNotFoundError) as error:
            raise ValueError("Unknown timezone.") from error
        return value

    @model_validator(mode="after")
    def consistent(self):
        from croniter import croniter

        if len(set(self.source_automation_ids)) != len(self.source_automation_ids) or any(
            not re.fullmatch(r"[a-f0-9]{32}", sid) for sid in self.source_automation_ids
        ):
            raise ValueError("Use unique source automation IDs.")
        if self.session_mode != "fixed" and self.session_source_run_id is not None:
            raise ValueError("A source run applies only to fixed-session mode.")
        if self.trigger == "cron" and (
            not self.cron
            or not croniter.is_valid(self.cron)
            or len(self.cron.split()) != 5
        ):
            raise ValueError("Use a five-field cron expression.")
        if self.trigger != "data_update" and (self.after_automation_id or self.required_publication_kind):
            raise ValueError("Publication prerequisites apply only to data-update triggers.")
        if self.trigger != "data_update" and self.data_update_source != "all":
            raise ValueError("Data update source applies only to data-update triggers.")
        if self.trigger != "cron" and self.cron:
            raise ValueError("Cron applies only to scheduled automations.")
        if len({(d.kind, d.id) for d in self.destinations}) != len(self.destinations):
            raise ValueError("Duplicate report destination.")
        if self.delivery == "automatic" and not self.destinations:
            raise ValueError("Choose a destination for automatic delivery.")
        return self


class AutomationRunCreate(StrictModel):
    request_key: str = Field(min_length=1, max_length=255)


class AutomationAction(StrictModel):
    action: Literal[
        "pause", "resume", "retry_failed", "approve_delivery", "approve_go",
        "cancel", "retry_stopped",
    ]


class FindingRecord(StrictModel):
    """One record_id-keyed finding saved by a task session."""

    record_id: str = Field(min_length=1, max_length=20)
    payload: dict

    @field_validator("record_id")
    @classmethod
    def valid_id(cls, value: str) -> str:
        from .models import valid_record_id

        normalized = str(value).strip()
        if not valid_record_id(normalized):
            raise ValueError("findings require exact numeric Record IDs")
        return normalized


class TaskReportFile(StrictModel):
    """An immutable agent-authored artifact for a shared group report."""

    path: str = Field(min_length=1, max_length=1000)
    sha256: str = Field(pattern=r"^[a-f0-9]{64}$")


class ReportMentions(StrictModel):
    all: bool = Field(default=False, strict=True)
    employee_ids: list[str] = Field(default_factory=list, max_length=100)

    @model_validator(mode="after")
    def exclusive(self):
        if self.all and self.employee_ids:
            raise ValueError("Choose all or specific employees, not both.")
        if any(not value.strip() for value in self.employee_ids):
            raise ValueError("Use verified employee principal IDs.")
        self.employee_ids = sorted(set(self.employee_ids))
        return self


from .card_bank import PersonalBank, TeamBank


class RecipientPackage(StrictModel):
    destination: AutomationDestination
    markdown: str = Field(max_length=100_000)
    files: list[TaskReportFile] = Field(default_factory=list)
    record_ids: list[str] = Field(default_factory=list)
    mentions: ReportMentions | None = None
    skip_reason: str | None = Field(default=None, min_length=1, max_length=2000)
    detail_panels: list[DetailPanel] = Field(default_factory=list, max_length=100)
    personal_bank: PersonalBank | None = None
    team_bank: TeamBank | None = None

    @model_validator(mode="after")
    def group_mentions(self):
        validate_panels(self.markdown, self.detail_panels, self.record_ids)
        if self.team_bank:
            if self.destination.kind != 'employee' or not self.markdown.strip():
                raise ValueError('Team Consolidations require an employee and a management summary.')
            if self.personal_bank and (self.personal_bank.business_date, self.personal_bank.preview) != (self.team_bank.business_date, self.team_bank.preview):
                raise ValueError('Personal tasks and Team Consolidations must use the same Bank date and preview mode.')
        if self.personal_bank:
            if self.destination.kind != 'employee':
                raise ValueError('Personal banks are for employees, not group or management reports.')
            declared = set(self.record_ids)
            if any(not set(case.record_ids).issubset(declared) for case in self.personal_bank.cases):
                raise ValueError('Declare every personal-bank customer in package.record_ids.')
        if self.skip_reason is not None:
            self.skip_reason = self.skip_reason.strip()
            if not self.skip_reason:
                raise ValueError("A recipient skip requires a nonblank reason.")
            if self.markdown.strip() or self.files or self.record_ids or self.mentions is not None or self.detail_panels or self.personal_bank or self.team_bank:
                raise ValueError("A skipped recipient cannot contain card text, files, customer IDs or mentions.")
        if self.mentions and (self.mentions.all or self.mentions.employee_ids):
            if self.destination.kind != "group" or not self.markdown.strip():
                raise ValueError("Mentions require a nonempty group card.")
        return self


class TaskPopulation(StrictModel):
    """Measured work population, independent of saved finding rows."""

    unit: Literal["calls", "customers", "items"]
    total: int = Field(ge=0)


class TaskCounter(StrictModel):
    """Agent-chosen display counter, not a completion or eligibility rule."""

    label: str = Field(min_length=1, max_length=80)
    value: int = Field(ge=0, strict=True)
    target: int | None = Field(default=None, ge=0, strict=True)

    @field_validator("label")
    @classmethod
    def single_line_label(cls, value):
        value = value.strip()
        if not value or any(ord(character) < 32 for character in value):
            raise ValueError("Use a nonblank single-line counter label.")
        return value


class RunStateRequest(StrictModel):
    """Task-session run-state tool input; the server pins the window and cursor."""

    action: Literal["get", "put", "save_findings", "preview_ready", "population", "progress", "read_findings", "replace_finding", "retract_finding", "report_recipients", "save_recipient_report", "save_recipient_reports", "send_ready", "history", "source_deliveries"]
    status: Literal["completed", "failed", "waiting_for_data"] | None = None
    summary: str = Field(default="", max_length=100_000)
    outputs_saved: bool = False
    deliver: bool = True
    # A report-producing run with zero findings explicitly records an empty
    # population; completion without delivery does not require findings.
    empty_population: bool = False
    error: str | None = Field(default=None, max_length=10_000)
    findings: list[FindingRecord] = Field(default_factory=list, max_length=500)
    report_files: list[TaskReportFile] = Field(default_factory=list)
    population: TaskPopulation | None = None
    counters: list[TaskCounter] | None = Field(default=None, max_length=8)
    finding_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    after: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    source_automation_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    source_delivery_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    sent_after: datetime | None = None
    sent_before: datetime | None = None
    history_run_id: str | None = Field(default=None, pattern=r"^[a-f0-9]{32}$")
    reports: list[RecipientPackage] = Field(default_factory=list, max_length=100)
    recipient_report: RecipientPackage | None = None
    replacement: FindingRecord | None = None
    reason: str = Field(default="", max_length=2000)


    @model_validator(mode="after")
    def consistent(self):
        source_fields = {"source_automation_id", "source_delivery_id", "sent_after", "sent_before"}
        if self.action == "source_deliveries":
            if not self.source_automation_id:
                raise ValueError("Choose a connected source automation.")
            if self.model_fields_set - (source_fields | {"action", "after", "claim_token"}):
                raise ValueError("Source deliveries are read-only.")
            if self.source_delivery_id and (self.after or self.sent_after or self.sent_before):
                raise ValueError("Choose a delivery detail or a dated list, not both.")
            for stamp in (self.sent_after, self.sent_before):
                if stamp and stamp.tzinfo is None:
                    raise ValueError("Delivery timestamps require a timezone.")
            if self.sent_after and self.sent_before and self.sent_after >= self.sent_before:
                raise ValueError("sent_before must be later than sent_after.")
            return self
        if self.model_fields_set & source_fields:
            raise ValueError("Source selectors require source_deliveries.")
        if self.action == "progress":
            if self.counters is None:
                raise ValueError("Supply the complete counter snapshot; [] clears it.")
            if self.model_fields_set - {"action", "counters", "claim_token"}:
                raise ValueError("Progress updates counters only, never completion or delivery.")
            labels = [item.label.casefold() for item in self.counters]
            if len(labels) != len(set(labels)):
                raise ValueError("Counter labels must be unique.")
            return self
        if self.counters is not None:
            raise ValueError("Use the progress action to publish counters.")
        if not self.deliver and (self.action != "put" or self.status != "completed" or not self.summary.strip()):
            raise ValueError("deliver=false requires a completed outcome and its reason in summary.")
        if self.reports and self.action not in {"save_recipient_reports", "send_ready"}:
            raise ValueError("Use save_recipient_reports or send_ready for a package batch.")
        if self.action == "history":
            if any([self.status, self.summary, self.outputs_saved, self.empty_population, self.error,
                    self.findings, self.report_files, self.population, self.finding_id,
                    self.replacement, self.reason, self.recipient_report]):
                raise ValueError("History is read-only; use history_run_id and after only.")
            return self
        if self.history_run_id is not None:
            raise ValueError("history_run_id is only used by history.")
        if self.action in {"report_recipients", "save_recipient_report", "save_recipient_reports", "send_ready"}:
            if any([self.status, self.summary, self.outputs_saved, self.empty_population, self.error,
                    self.findings, self.report_files, self.population, self.finding_id, self.after,
                    self.replacement, self.reason]):
                raise ValueError("Recipient reporting does not change analysis or approve delivery.")
            if (self.recipient_report is not None) != (self.action == "save_recipient_report"):
                raise ValueError("save_recipient_report requires a recipient_report package.")
            if (bool(self.reports)) != (self.action in {"save_recipient_reports", "send_ready"}):
                raise ValueError("Package batches require reports.")
            if self.action != "send_ready" and len({(p.destination.kind, p.destination.id) for p in self.reports}) != len(self.reports):
                raise ValueError("Each recipient must appear once in a batch.")
            return self
        if self.recipient_report is not None:
            raise ValueError("Use save_recipient_report for a recipient package.")
        if self.action in {"read_findings", "replace_finding", "retract_finding"}:
            if self.status or self.outputs_saved or self.error or self.findings or self.report_files or self.empty_population or self.summary or self.population:
                raise ValueError("Finding operations do not complete or approve a run.")
            if self.action == "read_findings":
                if self.finding_id or self.replacement or self.reason:
                    raise ValueError("Read findings accepts only an optional page cursor.")
            elif not self.finding_id or not self.reason.strip() or self.after:
                raise ValueError("A correction needs the current finding_id and reason.")
            elif (self.replacement is not None) != (self.action == "replace_finding"):
                raise ValueError("Replacement data is required only for replace_finding.")
            return self
        if self.finding_id or self.after or self.replacement or self.reason:
            raise ValueError("Use a finding operation for correction fields.")
        if self.action == "population":
            if self.population is None:
                raise ValueError("Report the measured population and unit.")
            if self.status or self.outputs_saved or self.error or self.findings or self.report_files or self.empty_population or self.summary:
                raise ValueError("Population reporting does not complete or approve a run.")
            return self
        if self.population is not None:
            raise ValueError("Use the population action to report the measured count.")
        if self.report_files:
            if self.action != "put" or self.status not in {"completed", "failed"}:
                raise ValueError("Declare report files with a completed or failed outcome.")
            if self.outputs_saved != (self.status == "completed"):
                raise ValueError("Failed-run files are drafts; only completed outputs use outputs_saved true.")
        if self.action == "save_findings":
            if not self.findings:
                raise ValueError("save_findings requires at least one finding.")
            if self.status is not None or self.outputs_saved or self.error:
                raise ValueError("save_findings carries findings only.")
            return self
        if self.findings:
            raise ValueError("Findings are saved with the save_findings action.")
        if self.action == "preview_ready":
            if not self.summary.strip():
                raise ValueError("A preview requires the scope summary.")
            if self.status is not None or self.outputs_saved or self.empty_population or self.error:
                raise ValueError("preview_ready carries the scope summary only.")
            return self
        if self.action == "put":
            if self.status is None:
                raise ValueError("Recording run state requires a completion status.")
            if self.status == "waiting_for_data":
                if not self.summary.strip() or self.outputs_saved or self.empty_population or self.report_files:
                    raise ValueError("Waiting requires a missing-data explanation, without completed outputs.")
            if self.status == "failed" and not (self.error or self.summary).strip():
                raise ValueError("Describe the failure.")
        return self


class AutomationReviewRequest(StrictModel):
    """Direct-chat automation_review tool input for the run's originator."""

    action: Literal["list", "inspect", "revise", "approve_go", "approve_delivery", "reject"]
    run_id: str | None = Field(default=None, min_length=32, max_length=32)
    reason: str = Field(default="", max_length=2_000)
    summary: str | None = Field(default=None, max_length=100_000)
    expected_revision: str | None = Field(default=None, pattern=r"^[a-f0-9]{64}$")

    @model_validator(mode="after")
    def consistent(self):
        if self.action == "revise":
            if not self.summary or not self.summary.strip() or not self.expected_revision:
                raise ValueError("Revision requires a nonempty summary and the inspected expected_revision.")
        elif self.summary is not None:
            raise ValueError("summary is only accepted for revise.")
        if self.expected_revision is not None and self.action not in {"revise", "approve_delivery"}:
            raise ValueError("expected_revision applies to report revision or delivery approval.")
        if self.action == "list":
            if self.run_id is not None or self.reason:
                raise ValueError("list takes no run or reason.")
            return self
        if self.run_id is None:
            raise ValueError("Choose the run to act on.")
        if self.action == "reject" and not self.reason.strip():
            raise ValueError("A rejection needs a reason.")
        return self


class JobResult(StrictModel):
    claim_token: str = Field(min_length=1, max_length=255)
    status: Literal["completed", "failed", "interrupted", "uncertain"]
    result: dict = Field(default_factory=dict)
    error: str | None = None
    retryable: bool = False


class JobLease(StrictModel):
    claim_token: str = Field(min_length=1, max_length=255)


class JobProgress(JobLease):
    content: str = Field(min_length=1, max_length=10000)


class ClaimedRunState(RunStateRequest):
    claim_token: str = Field(min_length=1, max_length=255)

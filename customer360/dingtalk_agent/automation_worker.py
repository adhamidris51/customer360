"""Independent automation worker using the bot's native Codex runtime.

Work is claimed from the API. Models retain native tools and completion semantics;
heartbeat loss cancels the current request and never starts a second copy silently.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import os
import socket
import signal
import sys
import time
from time import monotonic
import uuid
from pathlib import Path
from urllib.parse import quote

from .codex_app_server import CodexAppServer
from .codex_runner import CodexRunner, CodexRunError
from .config import AgentSettings
from .file_service import FileRequest, FileService
from .intelligence_client import IntelligenceClient, IntelligenceClientError, RetrievalAccess
from .runtime_workspace import RuntimeWorkspace
from .state import configured_event_state
from .workspace_files import read_workspace_file, write_workspace_file, WorkspaceFileError
from .automation_sessions import prepare_session, remember_session
from .dingtalk_files import DingTalkFileClient, FileDestination, FileNotSentError, MAX_FILE_BYTES
from .dingtalk_api import DingTalkRobotClient
from .ai_card import normalize_for_card

LOGGER = logging.getLogger(__name__)

RUN_STATE_TOOL = {
    "name": "run_state",
    "description": (
        "Read or record this automation run's durable state. action 'get' returns the "
        "pinned data window (since_at/through_at), the automation cursor watermark, "
        "destinations, delivery mode, data_update coverage, saved findings and recent run summaries/delivery outcomes. "
        "Use put status waiting_for_data when delivery requires evidence that "
        "has not arrived; no final delivery or cursor advance occurs (already submitted cards retain their receipts). Subsequent runs follow the configured trigger. action "
        "'save_findings' durably stores a batch of findings: one {record_id, payload} "
        "row per customer finding; saving identical content twice stores it once. "
        "Re-read 'get' afterwards and confirm findings_count matches what you saved. "
        "action 'put' records the session outcome. For successful work requiring no delivery, "
        "use status completed, deliver false and a summary explaining the outcome; no report or finding is required. "
        "Otherwise use status 'completed' with "
        "outputs_saved true only after every output is durably saved — accepted only "
        "when at least one finding is saved, or with empty_population true for a "
        "confirmed zero-population run — plus a brief report summary; or status "
        "'failed' with the reason. Confirmed completion advances the cursor; delivery-requested "
        "results become report-ready, while deliver false completes without reporting. Never claim saved outputs that "
        "do not exist. On a scope-preview run, action 'preview_ready' ends the "
        "session instead: it records the measured scope summary for the originator's "
        "go-ahead, with no findings and no full analysis. "
        "Action population saves the measured total and unit for the existing progress card; "
        "it does not pause, complete, approve or send a message. "
        "Action progress replaces the complete agent-reported counter snapshot for the owner's existing card: "
        "counters [{label,value,target?}], up to eight short labels, nonnegative integer values, optional targets; "
        "[] clears counters. Choose useful task-specific measures and update after meaningful saved progress, "
        "not every tool call. Reconcile saved progress after resume. Counters may be corrected downward; "
        "they do not certify completion, qualify findings or authorize delivery. "
        "source_deliveries reads explicitly connected source automations: list compact packages with IDs/recipients/receipts, "
        "then source_delivery_id for the frozen card and recorded corrections. Follow next_cursor as after. "
        "Acceptance is not proof of reading; sending is unconfirmed. Report date/purpose come from the original content, "
        "not execution date. Management copies are not personal assignments. No cross-workspace access. "
        "history lists this automation's runs newest first; pass next_cursor as after for more. "
        "With history_run_id, history returns that run's outcome, delivery receipts, report copies "
        "and paginated findings (after is then a finding cursor). It is read-only and cannot access "
        "other automations. Use these records for continuity; do not infer delivery from a ledger. "
        "read_findings returns current records with finding_id and next_cursor (pass as after). "
        "replace_finding takes the current finding_id, replacement {record_id,payload} and reason. "
        "retract_finding removes the specified finding_id from current outputs with a reason. "
        "The ID identifies the exact version; conflicting edits require a fresh read. "
        "Exact retries are safe, superseded rows stay in history and cannot be resurrected by save retries. "
        "Multiple findings per call are valid; decide which specific records need correction. "
        "When reports are warranted, report_recipients returns intended recipients, authorized customer IDs and saved packages. "
        "Write all recipient summaries/files in this same run session using its completed analysis. "
        "save_recipient_reports takes reports, an array of packages to save together, returning per-recipient success/errors. "
        "The singular save_recipient_report takes recipient_report {destination:{kind,id},markdown,files:[{path,sha256}],record_ids,mentions?,skip_reason?}. "
        "When requested by an owner with automations.schedule, group cards support mentions:{all:true} or mentions:{employee_ids:[verified employee principal IDs]}. Omit otherwise; no mentions on private cards or file-only packages. "
        "When a recipient needs no output, save a package with skip_reason explaining why, markdown empty, files [] and record_ids []; omit mentions. "
        "This explicitly handles the recipient without sending anything. Missing packages still block completion. Skips are not send_ready cards. "
        "Choose each recipient's customer subset according to the task; returned IDs are an access ceiling, not mandatory membership. "
        "Declare every customer represented in that package, all within its authorized IDs. Overlapping access is not an assignment conflict. "
        "Files support XLSX, PDF, DOC, DOCX, ZIP or RAR, at most 20 MiB each. Fix errors here. "
        "After your final file edit, call report_recipients: report_current includes saved-file hash checks; "
        "report_file_errors identifies changed/missing files. Verify content and re-save every affected package, "
        "including earlier successes if a generator rewrote their files. Recheck until all requested packages "
        "are current before completing; a new local manifest alone does not update saved packages. "
        "Saving reports remains private. In automatic-delivery runs, send_ready with reports submits confirmed cards "
        "immediately while investigation continues: nonempty markdown or personal_bank, record_ids nonempty, files empty. "
        "The agent chooses readiness and recipients. Review-first/preview runs cannot send early. "
        "Identical retries return the same job; overlapping customer IDs for the same recipient are rejected. "
        "Check each queued/error result and report_recipients.ready_deliveries; queued is not delivered. "
        "Do not recreate failed or uncertain batches to bypass receipts. Final packages contain only remaining "
        "card content; consolidated files may include all results. If a recipient needs nothing further after "
        "early cards, save an explicit final package with markdown empty, files empty and record_ids empty. "
        "Files remain for final completion. Delivery workers only send saved packages."
    ),
    "inputSchema": {
        "type": "object",
        "additionalProperties": False,
        "properties": {
            "action": {"type": "string", "enum": ["get", "put", "save_findings", "preview_ready", "population", "progress", "read_findings", "replace_finding", "retract_finding", "report_recipients", "save_recipient_report", "save_recipient_reports", "send_ready", "history", "source_deliveries"]},
            "counters": {"type": "array", "maxItems": 8,
                "description": "Complete agent-reported display snapshot; [] clears it. Only with action progress.",
                "items": {"type": "object", "additionalProperties": False,
                    "properties": {"label": {"type": "string", "minLength": 1, "maxLength": 80},
                                   "value": {"type": "integer", "minimum": 0},
                                   "target": {"type": "integer", "minimum": 0}},
                    "required": ["label", "value"]}},
            "recipient_report": {"type": "object", "additionalProperties": False,
                "properties": {
                    "destination": {"type": "object", "additionalProperties": False,
                        "properties": {"kind": {"type": "string", "enum": ["employee", "group"]}, "id": {"type": "string"}},
                        "required": ["kind", "id"]},
                    "markdown": {"type": "string"},
                    "skip_reason": {"type": "string", "minLength": 1, "maxLength": 2000, "description": "Explicit reason for no output to this recipient; requires empty markdown, files and record_ids, no mentions."},
                    "mentions": {"type": "object", "additionalProperties": False,
                        "description": "Optional group notification; owner needs automations.schedule. Only when requested. Choose all or verified employee principal IDs, not both. Omit for no mention.",
                        "properties": {"all": {"type": "boolean"}, "employee_ids": {"type": "array", "maxItems": 100, "items": {"type": "string"}}}},
                    "record_ids": {"type": "array", "items": {"type": "string"}},
                    "files": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                        "properties": {"path": {"type": "string"}, "sha256": {"type": "string"}}, "required": ["path", "sha256"]}}},
                "required": ["destination", "markdown", "record_ids", "files"]},
            "source_automation_id": {"type": "string", "description": "Explicitly connected source automation for source_deliveries."},
            "source_delivery_id": {"type": "string", "description": "Get one frozen source package, receipts and finding corrections; omit for compact list."},
            "sent_after": {"type": "string", "description": "Inclusive delivery/attempt timestamp with timezone; not the business report date."},
            "sent_before": {"type": "string", "description": "Exclusive delivery/attempt timestamp with timezone."},
            "history_run_id": {"type": "string", "description": "Run from this automation to inspect with history."},
            "finding_id": {"type": "string", "description": "Current record ID from read_findings."},
            "after": {"type": "string", "description": "next_cursor from read_findings; omit for the first page."},
            "reason": {"type": "string", "description": "Why this specific record is corrected or retracted."},
            "replacement": {"type": "object", "additionalProperties": False,
                "properties": {"record_id": {"type": "string"}, "payload": {"type": "object"}},
                "required": ["record_id", "payload"]},
            "population": {"type": "object", "additionalProperties": False,
                "properties": {"unit": {"type": "string", "enum": ["calls", "customers", "items"]},
                               "total": {"type": "integer", "minimum": 0}},
                "required": ["unit", "total"]},
            "status": {"type": "string", "enum": ["completed", "failed", "waiting_for_data"]},
            "summary": {
                "type": "string",
                "description": "Brief report of what was produced and where it is saved.",
            },
            "deliver": {"type": "boolean", "default": True, "description": "Set false with a completed outcome and summary when no report delivery is warranted. Does not grant delivery approval."},
            "outputs_saved": {"type": "boolean", "default": False},
            "report_files": {"type": "array", "description": "Agent-authored shared group report files in this run workspace; recipient reports are AI-authored from their authorized saved findings.",
                "items": {"type": "object", "properties": {
                    "path": {"type": "string"}, "sha256": {"type": "string"}},
                    "required": ["path", "sha256"], "additionalProperties": False}},
            "empty_population": {
                "type": "boolean",
                "default": False,
                "description": "True only when the run's population is confirmed empty.",
            },
            "error": {"type": "string"},
            "findings": {
                "type": "array",
                "maxItems": 500,
                "items": {
                    "type": "object",
                    "additionalProperties": False,
                    "properties": {
                        "record_id": {
                            "type": "string",
                            "description": "Exact numeric Record ID.",
                        },
                        "payload": {
                            "type": "object",
                            "description": "The finding/report row for this customer.",
                        },
                    },
                    "required": ["record_id", "payload"],
                },
            },
        },
        "required": ["action"],
    },
}

DELIVER_TOOL = {
    "name": "deliver",
    "description": (
        "Report this run's live delivery status: mode, approved destinations and the "
        "per-destination platform delivery state. Delivery itself is executed by the "
        "platform after the run is report-ready; review mode waits for approval "
        "first. This tool never sends anything."
    ),
    "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False},
}

RUN_STATE_TOOL["inputSchema"]["properties"]["reports"] = {
    "type": "array", "minItems": 1, "maxItems": 100,
    "items": RUN_STATE_TOOL["inputSchema"]["properties"]["recipient_report"],
    "description": "Recipient packages saved together; markdown contains the AI-authored DingTalk card text.",
}

from .detail_panels import PANEL_GUIDANCE, panel_schema
RUN_STATE_TOOL['description'] += ' ' + PANEL_GUIDANCE
RUN_STATE_TOOL['inputSchema']['properties']['recipient_report']['properties']['detail_panels'] = panel_schema()
from .card_bank import BANK_GUIDANCE, bank_schema, team_bank_schema
RUN_STATE_TOOL['description'] += ' ' + BANK_GUIDANCE
RUN_STATE_TOOL['inputSchema']['properties']['recipient_report']['properties']['personal_bank'] = bank_schema()
RUN_STATE_TOOL['inputSchema']['properties']['recipient_report']['properties']['team_bank'] = team_bank_schema()

TASK_TOOLS = [DELIVER_TOOL]


def conversation_for_job(job):
    if job.get("phase") in {"task", "consolidate"}:
        return "automation:task:" + job["run_id"]
    return "automation:delivery:" + job["job_id"]  # Lifecycle key only; delivery never calls Codex.


def retryable_failure(error):
    if isinstance(error, IntelligenceClientError):
        return error.retryable
    if isinstance(error, CodexRunError):
        # Capacity is sometimes supplied only as native error text. Do not turn
        # quota/auth failures or unconfirmed transport outcomes into model retries.
        return (error.code in {"server_overloaded", "internal_server_error"}
                or "selected model is at capacity" in str(error).lower())
    return False


def memory_metrics():
    values = {}
    for line in Path("/proc/meminfo").read_text().splitlines():
        key, value, *_ = line.split()
        values[key.rstrip(":")] = int(value) * 1024
    total = values["MemTotal"]
    used = total - values["MemAvailable"]
    # Cgroup figures represent the configured container boundary, when present.
    try:
        limit = Path("/sys/fs/cgroup/memory.max").read_text().strip()
        if limit != "max":
            total = int(limit)
            used = int(Path("/sys/fs/cgroup/memory.current").read_text())
    except (OSError, ValueError):
        pass
    return {
        "memory_used_bytes": used,
        "memory_limit_bytes": total,
        "memory_percent": round(used / total * 100, 1),
        "host_available_bytes": values["MemAvailable"],
    }


class AutomationWorker:
    def __init__(self, settings, *, slots=2):
        if slots < 1:
            raise ValueError("Worker slots must be positive.")
        self.settings = settings
        self.slots = slots
        self.id = socket.gethostname() + ":" + uuid.uuid4().hex
        self.client = IntelligenceClient(
            base_url=str(settings.intelligence_api_url),
            service_token=str(settings.intelligence_service_token),
            query_timeout_seconds=settings.intelligence_query_timeout_seconds,
        )
        self.runtime = RuntimeWorkspace(settings.runtime_dir)
        self.state = configured_event_state(settings.state_path)
        self.state.initialize()
        import dingtalk_stream

        credential = dingtalk_stream.Credential(
            str(settings.dingtalk_app_key), str(settings.dingtalk_app_secret)
        )
        client = dingtalk_stream.DingTalkStreamClient(credential)
        from .ai_card import DingTalkAiCardClient
        self.cards = DingTalkAiCardClient(client, template_id=settings.card_template_id)
        self.files = DingTalkFileClient(
            access_token=client.get_access_token,
            robot_code=str(settings.dingtalk_robot_code or settings.dingtalk_app_key),
        )
        self.robot = DingTalkRobotClient(
            access_token=client.get_access_token,
            robot_code=str(settings.dingtalk_robot_code or settings.dingtalk_app_key),
        )
        self.codex = CodexAppServer(
            settings.codex_command,
            runner=CodexRunner(runtime_dir=settings.runtime_dir, model=settings.model,
                               automation_model_overrides=settings.automation_model_overrides,
                               reasoning_effort=settings.reasoning_effort),
            state=self.state,
            session_ttl_seconds=0,
            request_timeout_seconds=settings.codex_request_timeout_seconds,
            intelligence=self.client,
            files=FileService(self.files, self.state),
        )
        self.tasks = set()
        self.health_path = Path("/tmp/customer360-automation-heartbeat")

    async def api(self, path, payload=None):
        return await asyncio.to_thread(
            self.client._request,
            "POST",
            "/internal/v1/automations/" + path,
            service=True,
            payload=payload or {},
            timeout_seconds=(
                10 if path.endswith("/heartbeat") else
                self.settings.intelligence_query_timeout_seconds
                if path.split("?", 1)[0].endswith(("/select", "/records", "/history"))
                else self.settings.codex_request_timeout_seconds
            ),
        )

    async def run(self):
        from .automation_progress import progress_loop
        progress = asyncio.create_task(progress_loop(self.api, self.cards, self.settings.access_url))
        try:
            while True:
                try:
                    await self.api("tick")
                    await self.api(
                        "workers/" + quote(self.id, safe=""),
                        {
                            **memory_metrics(),
                            "slots": self.slots,
                            "active": len(self.tasks),
                        },
                    )
                    self.health_path.write_text(str(time.time()))
                    # One transport-only slot keeps ready cards moving when all
                    # model slots are occupied. It cannot start another model turn.
                    while len(self.tasks) < self.slots + 1:
                        response = await self.api(
                            "claim?worker_id=" + quote(self.id, safe="")
                            + ("&delivery_only=true" if len(self.tasks) >= self.slots else "")
                        )
                        if not response.get("job"):
                            break
                        task = asyncio.create_task(self.execute(response["job"]))
                        self.tasks.add(task)
                        task.add_done_callback(self.tasks.discard)
                except Exception:
                    LOGGER.exception("Automation polling failed; no new work started")
                await asyncio.sleep(5)
        finally:
            progress.cancel()
            await asyncio.gather(progress, return_exceptions=True)
            for task in self.tasks:
                task.cancel()
            await asyncio.gather(*self.tasks, return_exceptions=True)
            await self.codex.close()

    async def heartbeat(self, prefix, lease):
        # The server expires claims after 120 seconds. Stop before that boundary;
        # a brief API outage must not cancel otherwise healthy analysis.
        last_ack = monotonic()
        delay = 20
        while True:
            await asyncio.sleep(delay)
            request_started = monotonic()
            remaining = 90 - (request_started - last_ack)
            if remaining <= 0:
                raise IntelligenceClientError("Heartbeat ownership could not be confirmed within 90 seconds.")
            try:
                await asyncio.wait_for(self.api(prefix + "heartbeat", lease),
                                       timeout=min(10, remaining))
            except (IntelligenceClientError, asyncio.TimeoutError) as error:
                if isinstance(error, IntelligenceClientError) and not error.retryable:
                    raise
                LOGGER.warning("Transient automation heartbeat failure; retrying existing claim")
                delay = min(3, max(0, 90 - (monotonic() - last_ack)))
            else:
                # Use request start as a conservative acknowledgement time.
                last_ack = request_started
                delay = 20

    async def execute(self, job):
        prefix = "jobs/" + job["job_id"] + "/"
        conversation = conversation_for_job(job)
        lease = {"claim_token": job["claim_token"]}

        processing = asyncio.create_task(self.process(job, prefix, lease))
        pulse = asyncio.create_task(self.heartbeat(prefix, lease))
        result_ready = False
        try:
            done, _ = await asyncio.wait(
                {processing, pulse}, return_when=asyncio.FIRST_COMPLETED
            )
            if pulse in done:
                await pulse
                raise RuntimeError("Worker heartbeat stopped.")
            result = await processing
            result_ready = True
            await self.publish_result(job, {**lease, "status": "completed", "result": result})
        except asyncio.CancelledError:
            processing.cancel()
            await asyncio.gather(processing, return_exceptions=True)
            try:
                await self.api(
                    prefix + "complete",
                    {
                        **lease,
                        "status": "uncertain"
                        if result_ready or self.codex.has_unconfirmed_turn(conversation)
                        else "interrupted",
                        "error": "Worker stopped.",
                    },
                )
            except Exception:
                LOGGER.warning("Interrupted automation outcome could not be recorded")
            raise
        except Exception as error:
            processing.cancel()
            await asyncio.gather(processing, return_exceptions=True)
            LOGGER.exception("Automation job failed")
            try:
                uncertain = self.codex.has_unconfirmed_turn(conversation) or (
                    result_ready and retryable_failure(error))
                await self.publish_result(
                    job,
                    {
                        **lease,
                        "status": "uncertain"
                        if uncertain
                        else "failed",
                        "error": type(error).__name__ + ": " + str(error),
                        "retryable": not result_ready and not uncertain and retryable_failure(error),
                    },
                )
            except Exception:
                LOGGER.warning("Automation failure could not be recorded")
        finally:
            pulse.cancel()
            await asyncio.gather(pulse, return_exceptions=True)

    async def publish_result(self, job, payload):
        # Save outside the model sandbox before sending. Keep completed work if
        # the API remains unavailable, including across a worker restart.
        path = None
        if payload["status"] == "completed":
            directory = self.settings.state_path.parent / "automation-results"
            directory.mkdir(parents=True, exist_ok=True, mode=0o700)
            name = job["job_id"] + "-" + hashlib.sha256(job["claim_token"].encode()).hexdigest()[:16]
            path = directory / (name + ".json")
            temporary = directory / (name + ".tmp")
            with temporary.open("w", encoding="utf-8") as output:
                output.write(json.dumps({"job_id": job["job_id"], "completion": payload}, ensure_ascii=False))
                output.flush()
                os.fsync(output.fileno())
            os.replace(temporary, path)
        for attempt in range(3):
            try:
                outcome = await self.api("jobs/" + job["job_id"] + "/complete", payload)
                if path is not None:
                    try:
                        path.unlink(missing_ok=True)
                    except OSError:
                        LOGGER.warning("Acknowledged automation checkpoint could not be removed")
                return outcome
            except IntelligenceClientError as error:
                if not error.retryable or attempt == 2:
                    raise
                await asyncio.sleep((1, 3)[attempt])

    async def process(self, job, prefix, lease):
        if job["phase"] == "deliver":
            return await self.deliver(prefix, lease)
        if job["phase"] not in {"task", "consolidate"}:
            raise ValueError("Historical case jobs are read-only.")

        session_payload: dict = {}

        async def access():
            result = await self.api(prefix + "session", lease)
            session_payload.update(result)
            return RetrievalAccess(
                principal_id=result["principal_id"],
                role="automation",
                token=result["token"],
                expires_at=result["expires_at"],
                workspace_id=result["workspace_id"],
                workflow_id=result["workflow_id"],
            )

        granted = await access()
        from .automation_mcp import prepare_task
        prepare_task(self.client, job, self.runtime.for_access(granted).cwd,
                     self.settings.state_path.parent / "automation-mcp", runtime_dir=self.runtime.root)
        if job["phase"] == "consolidate":
            return await self.consolidate(job, granted, access)
        return await self.task(job, granted, access, session_payload)

    async def consolidate(self, job, granted, access):
        prompt = """Continue this run's existing conversation to prepare additional recipient reports.
The analysis and original report are already complete. Do not repeat analysis or
change its findings, window or schedule. This follow-up is already approved for
report preparation and delivery to the destinations exposed by run_state.
Read run_state get and report_recipients. Reuse your saved results and files; use
read_findings when necessary. Prepare all missing or outdated recipient packages
together here, following the original reporting instructions and frozen skills.
Keep each package within its returned authorized customer IDs. A TL may own
customers personally as well as manage a team; do not duplicate them.
Use your judgment for useful summaries, tables and files. Keep literal source text
in spreadsheets, not executable formulas. Save each package with
run_state save_recipient_report, correct tool errors here, and confirm every
requested employee or group has report_current true using report_recipients before ending.
After any file regeneration, verify and re-save every affected package, not only
previously failed entries. Do not rewrite unrelated registered files. Fix any
report_file_errors and recheck the saved packages after your final file edit.
Do not send files yourself or claim they were delivered. Existing delivery workers
will send the saved summaries first and files second, recording actual receipts.
"""
        prompt = self.trigger_prompt(job, granted, prompt)
        response = await self.answer(job, prompt, granted, access, extra_tools=TASK_TOOLS)
        return {"summary": response.markdown}

    async def task(self, job, granted, access, session_payload):
        definition = job["definition"]
        skills = "\n\n".join(
            "## " + s["display_name"] + "\n" + s["content"]
            for s in definition.get("skills", [])
        )
        file_request = None
        destination = session_payload.get("file_destination")
        if destination:
            file_request = FileRequest(
                message_id="automation-task:" + job["job_id"],
                report_run_id=job["run_id"], defer_delivery=True,
                destination=FileDestination(
                    str(destination["conversation_type"]),
                    str(destination["conversation_id"]),
                    str(destination["staff_id"]),
                ),
            )
        if definition.get("preview_pending"):
            outcome = """This run is a scope preview only. Measure the population and volume inside the
pinned window and describe the intended outputs. Do NOT run the full analysis, do
NOT save findings and do NOT send anything. Then call run_state (action
"preview_ready") with the scope summary and end the session; the originator
decides whether the full run goes ahead. If the preview cannot be completed, call
run_state (action "put") with status "failed" and the reason."""
        else:
            outcome = f"""preview_before_run is {"on" if definition.get("preview_before_run") else "off"} for this task.
When the task is fulfilled without report delivery, call run_state (action "put")
with status "completed", deliver false and a summary of the outcome; no files or
recipient packages are required. Decide whether reporting is warranted from the
user's task and evidence. Zero results may warrant a report when the task asks for it.
Before declaring completion, reconcile every mandatory requirement in the task against
the actual result, including coverage and any per-recipient targets. A finished batch,
saved files or disclosed limitations do not establish that the whole task is fulfilled.
Continue unfinished investigation where evidence remains available. Unreviewed or
unresolved cases do not establish exhausted qualified supply. Never weaken criteria,
fabricate results or silently substitute a partial deliverable for a required outcome.
If a material blocker prevents completion, save progress and explain that blocker
with status "failed", or "waiting_for_data" when delivery requires evidence still to arrive.
An owner-approved partial outcome is distinct from independently deciding to stop.
Otherwise, when the task is fulfilled and every required output is durably saved, call run_state (action "put") with status
"completed", outputs_saved true and a brief report summary. If the task cannot be
completed, call run_state (action "put") with status "failed" and the reason. Never
claim saved outputs that do not exist."""
            approved_scope = str((job.get("payload") or {}).get("approved_scope") or "").strip()
            if approved_scope:
                outcome += "\nThe originator reviewed and approved this scope for the full run:\n" + approved_scope
        if definition.get("preview_pending"):
            handoff = "Execution stage: scope preview only; full analysis has not been authorized yet."
        else:
            authorization = (job.get("payload") or {}).get("execution_authorization") or {}
            handoff = (
                "Execution stage: AUTHORIZED ANALYSIS. The platform accepted the run request "
                "or approved trigger for this frozen task. Execution authorization: "
                + json.dumps(authorization) + ". "
                "Any initial show-count / wait-for-go-ahead setup step in the task instructions "
                "has already been satisfied by the initiating chat or approved trigger. "
                "Proceed with the approved analysis; do not repeat that approval request or call "
                "preview_ready. Preserve all business instructions and evidence boundaries. "
                "If a new material ambiguity prevents execution, report that specific blocker. "
                "Authorization to analyze is separate from report delivery: review mode still "
                "requires the owner's delivery approval."
            )
        if int(job.get("attempt") or 0) > 0:
            handoff += (
                " This is a continuation of the same run, session and workspace after a failed "
                "attempt. Inspect saved run state and workspace checkpoints first. Reconcile "
                "completed evidence by its source identifiers and continue unfinished work; "
                "do not overwrite or repeat completed analysis merely because this turn restarted."
            )
        prompt = f"""Run this Customer360 task as one agent session.
The workflow/ directory is persistent working context shared only within this
automation. Read relevant notes/ledgers when helpful, maintain continuity for future
runs, and use run_state history to retrieve previous runs and actual delivery
receipts on demand. Keep original reports in this run directory; use shared files
for working context, not as a substitute for authoritative receipts or fresh data.
Coordinate subagent writes through the run manager. Do not import the main chat's
workspace. The configured session mode is {definition.get("session_mode", "per_run")};
fixed mode retains conversation history, while per_run starts a new conversation.
Use customer360_task MCP run_state for current task state, saves, population and corrections.
Explicit source connections: {json.dumps(definition.get("source_automation_ids", []))}.
Use run_state source_deliveries for those sources only; history remains this automation's own runs.
An older resumed thread may still list an earlier dynamic run_state; prefer the MCP
version so you have the current capabilities without losing conversation context.
Coordinate source assignments and completed work through your existing run ledger,
including any cases you review yourself. Check for overlapping whole assessments
before saving subagent outputs; multiple distinct findings per call remain valid.
If a recoverable mistake is found, inspect saved findings, correct or retract the
specific records with run_state, verify the persisted result and continue unfinished
work. Editing a local file alone does not correct saved records. Do not declare the
run failed merely because a repairable duplicate or evidence mistake occurred.
For this task's agreed evidence format, verify required quotations against the
source before saving. Missing/unrecognized evidence is unvalidated, not a passed check.
Keep analytical judgment and output shape instruction-led; no extra business rules.
Use brief commentary for meaningful progress, new evidence, or a blocker, not
repeated still-working messages. The platform saves these updates in
run details; only settled outcomes return to the original chat. Do not send separate
progress messages or poll for replies.
The platform pins the data window and cursor for this run; call run_state (action "get")
to read the authoritative window before starting, and scope the work to it unless the
instructions say otherwise.
When delivery requires missing data, record waiting_for_data and what is needed.
A clock-based task follows its schedule; a data-update task follows publications.
Do not poll or invent a separate watcher. No task is restricted by its name or category.
If your run_state tool exposes the population action, once you have established
the selected population from data, call run_state with
action "population" and population {{"unit": "calls" (or "customers"/"items"), "total": measured_count}}.
For call analysis count distinct selected calls, not findings or customers. Report
zero only after confirming an empty population. If scope changes, update the count.
This updates the existing tracker only; continue working without waiting for approval.
Use run_state action "progress" to publish a few useful task-specific counters for
the owner's existing card: counters [{{"label":"Cases reviewed","value":12,"target":40}}].
Choose labels and measures that reflect the actual task; distinguish saved findings
from selected outcomes and completed recipients when relevant. Send the full snapshot
after meaningful saved progress, not every tool call; [] clears it. On resume, read
the saved counters with get and reconcile them with evidence before updating. The
coordinator owns the snapshot; delegates report results to it. These are explicitly
agent-reported, not independent verification, completion gates or delivery approval.
Delivery mode: {definition.get("delivery")}. Approved destinations: {json.dumps(definition.get("destinations", []), ensure_ascii=False)}.
When the task authorizes early cards and delivery mode is automatic, submit confirmed
card packages through customer360_task.run_state send_ready and continue investigating.
Read its current tool contract; queued is not delivered. Final packages/files wait for
completion; review mode keeps everything private until approval. The legacy deliver
tool only reads status, not sending. Register finished files through run_state report_files;
the original chat owns private review delivery and its acknowledgement. Do not send
review attachments from this background session. customer360_files_send will return
handoff_required here without sending. Prepare the agreed reporting content using
the selected skill so the original chat can present it without repeating analysis.
For a recipient with nothing to send, save an explicit skip_reason with empty markdown,
files and record_ids, and no mentions. Do not invent an empty card or leave a missing package.
Save every per-customer finding with run_state (action "save_findings") as
{{"record_id", "payload"}} rows as you produce them. At delivery the platform selects
only the rows you choose for each approved recipient under the task instructions.
Recipient customer allocations do not restrict report contents; you are responsible for
correct audience separation. Retrieval remains owner-scoped. Do not retract a valid
finding merely because several recipients can access it. When reporting is warranted, during this session's final
consolidation call run_state report_recipients for the intended audiences and their
available saved customer IDs. Write each employee's and group's summary and files here from your
completed analysis and these frozen instructions/skills. Save each package with
run_state save_recipient_reports with a reports array, inspect each returned success/error,
before completing. Correct failed packages without rewriting unrelated registered files.
If a generator does rewrite other files, verify the final content and re-save EVERY
affected package with its final hashes, including earlier successful packages.
After the final file edit/save, call report_recipients and check every requested
package has report_current true; fix report_file_errors and recheck before completing.
Validate the actual saved packages, not just a regenerated local manifest. A rejected
completion is a tool error to correct in this session, not successful completion.
Keep each package within the declared customer IDs; do not duplicate TL-owned
customers. You may use subagents when useful, but no separate session per recipient
is required. Delivery workers only send your saved packages after the applicable
approval. If reporting is warranted, do not defer its authoring until after completion.
Report formats describe reports that are needed; they do not require creating
empty artifacts or notifying recipients merely because a trigger fired.
You may create shared group reports in any supported file format/layout, including
multiple sheets or separate reports as required by the task. Save an explicit group
package with its recipient-facing Markdown and only that group's intended attachments;
never use an internal completion summary or the collection of all recipient files as
the group package. report_files registers artifacts for private review, not group delivery.
Declare their relative paths and SHA-256 hashes in report_files at completion. If the run fails but files survive, declare those same
paths/hashes with status failed and outputs_saved false so the owner can inspect the
original drafts. Draft availability does not complete the run or authorize delivery.
They are verified before report-ready and again before
sending to its approved group covering the report customers. Recipient reports reuse
saved findings; preserve enough detail to satisfy the output contract without redoing
analysis. Do not embed other customers in a finding.
Confirm with run_state (action "get") that findings_count matches what you saved.
If the confirmed population is empty, record empty_population true at completion.
{outcome}

Task instructions:
{definition["instructions"]}
Selected skills, frozen for this run:
{skills}

Platform execution handoff (current stage, not a change to business requirements):
{handoff}"""
        prompt = self.trigger_prompt(job, granted, prompt)
        await self.answer(
            job,
            prompt,
            granted,
            access,
            file_request=file_request,
            extra_tools=TASK_TOOLS,
        )
        return {"task": "session_finished"}

    def trigger_prompt(self, job, granted, instructions):
        """Store externally supplied instructions inside the assigned workspace."""
        workspace = self.runtime.for_access(granted).cwd
        content = instructions.encode("utf-8")
        path = ".platform/" + job["phase"] + "-instructions-" + hashlib.sha256(content).hexdigest()[:20] + ".txt"
        try:
            write_workspace_file(workspace, path, content)
        except (FileExistsError, WorkspaceFileError):
            if read_workspace_file(workspace, path, max_bytes=len(content) + 1)[1] != content:
                raise ValueError("The generated run instructions changed; refusing to use altered guidance.")
        return (f"Start or continue run {job['run_id']} ({job['phase']}). "
                f"Re-read {path} and its referenced automation instructions before proceeding; "
                "they may have changed.")

    async def answer(self, job, prompt, granted, access, *,
                     file_request=None, extra_tools=None):
        continuation = (job.get("payload") or {}).get("native_continuation")
        if continuation:
            saved = self.state.active_codex_session(
                conversation_id=conversation_for_job(job), ttl_seconds=0)
            if (job["phase"] != "task" or not saved
                    or saved.thread_id != continuation.get("thread_id")
                    or not isinstance(continuation.get("prompt"), str)
                    or not continuation["prompt"].strip()):
                raise ValueError("Approved continuation session/prompt does not match; no turn started.")
            prompt = continuation["prompt"]
        expected_thread = prepare_session(self.state, job, conversation_for_job(job))
        if continuation:
            expected_thread = continuation["thread_id"]
        if (job.get("retry_count", 0) > 0
                and "selected model is at capacity" in (job.get("error") or "").lower()
                and self.state.active_codex_session(
                    conversation_id=conversation_for_job(job), ttl_seconds=0)):
            if ".platform/" not in prompt:
                prompt = "Continue."
        audit = "automation-" + job["job_id"] + "-" + str(job["attempt"] + 1)
        started = time.perf_counter()
        await asyncio.to_thread(
            self.client.start_usage_turn,
            {
                "audit_turn_id": audit,
                "principal_id": job["owner_id"],
                "corp_id": str(self.settings.dingtalk_corp_id),
                "staff_id": job["owner_id"],
                "display_name": job["definition"]["name"],
                "role": "automation",
                "conversation_type": "other",
                "conversation_id": "automation:" + job["run_id"],
                "source_message_id": audit,
                "message_text": prompt,
                "access_status": "active",
            },
        )
        status = "failed"
        reply = None
        updates = asyncio.Queue(maxsize=1)
        last_progress = ""

        def progress(content):
            nonlocal last_progress
            if not content.strip() or content == last_progress:
                return
            last_progress = content
            if updates.full():
                updates.get_nowait()
            updates.put_nowait(content)

        async def publish_updates():
            while True:
                content = await updates.get()
                try:
                    await self.api("jobs/" + job["job_id"] + "/progress",
                                   {"claim_token": job["claim_token"], "content": content})
                except Exception:
                    LOGGER.warning("Task progress could not be recorded; analysis continues")
                # Coalesce actual commentary, never wake the model on a timer.
                await asyncio.sleep(60)

        reporter = asyncio.create_task(publish_updates()) if job["phase"] == "task" else None
        try:
            reply = await self.codex.answer(
                audit_turn_id=audit,
                conversation_id=conversation_for_job(job),
                request=prompt,
                **({"expected_thread_id": expected_thread} if expected_thread else {}),
                requester_key=granted.principal_id,
                scoped_access=granted,
                refresh_access=access,
                **({"on_progress": progress} if reporter is not None else {}),
                **({"file_request": file_request} if file_request is not None else {}),
                **({"extra_tools": extra_tools} if extra_tools is not None else {}),
            )
            status = "completed"
        finally:
            if reporter is not None:
                reporter.cancel()
                await asyncio.gather(reporter, return_exceptions=True)
            await asyncio.to_thread(
                self.client.complete_usage_turn,
                audit,
                {
                    "status": status,
                    "response_text": reply.markdown if reply else None,
                    "total_latency_ms": round((time.perf_counter() - started) * 1000),
                    **self.codex.take_audit_token_usage(audit),
                },
            )
            remember_session(self.state, job, conversation_for_job(job))
        return reply

    async def _send_part(self, prefix, lease, part, send):
        claim = await self.api(prefix + "delivery/" + part, lease)
        if claim["status"] == "accepted":
            return
        try:
            await asyncio.to_thread(send)
        except FileNotSentError:
            if part.isdigit():
                await self.api(prefix + "delivery/" + part + "?not_sent=true", lease)
            raise
        await self.api(prefix + "delivery/" + part + "?accepted=true", lease)

    async def deliver(self, prefix, lease):
        data = await self.api(prefix + "delivery", lease)
        return await self.deliver_task(prefix, lease, data)

    async def deliver_task(self, prefix, lease, data):
        """Deliver the persisted AI-authored package in order with durable receipts."""
        report = data["report"]
        target = data["target"]
        destination = FileDestination(
            "2" if data["kind"] == "group" else "1",
            target.get("conversation_id", ""),
            target.get("staff_id", ""),
        )
        if report.get("delivery_batch_id"):
            root = self.runtime.root / "deliveries" / report["delivery_batch_id"]
        else:
            root = self.runtime.for_access(
                RetrievalAccess(
                    principal_id=target["principal_id"],
                    role="automation",
                    token="",
                    expires_at="",
                    workspace_id=report["workspace_id"],
                )
            ).cwd
        files = []
        if report["files"] and all(file.get("sha256") for file in report["files"]):
            for file in report["files"]:
                _, content = read_workspace_file(root, file["path"], max_bytes=MAX_FILE_BYTES)
                if hashlib.sha256(content).hexdigest() != file["sha256"]:
                    raise ValueError("Shared report changed after completion.")
                files.append({**file, "bytes": len(content)})
        elif report["files"]:
            raise ValueError("Report files must be authored and saved with verified hashes before delivery.")
        markdown = report["markdown"]

        banked = bool(report.get('personal_bank') or report.get('team_bank'))
        # A pre-upgrade frozen bank may already have been accepted before its
        # separate file send. Preserve that job's original transport/receipts.
        if report.get('bank_delivery') and files and 'bank_files' not in report:
            banked = False
        if banked and files:
            from .card_bank import publish_bank_files
            data = await publish_bank_files(self, prefix, lease, data, destination, root, files)
            report = data['report']

        if report.get('bank_delivery'):
            from .card_bank import deliver_bank
            await deliver_bank(self.cards, self.api, prefix, lease, destination.staff_id)

        if markdown.strip() and not report.get('team_bank'):
            claim = await self.api(prefix + "delivery/markdown", lease)
            if claim["status"] != "accepted":
                from types import SimpleNamespace
                await self.cards.start(SimpleNamespace(
                    conversation_type=destination.conversation_type,
                    conversation_id=destination.conversation_id,
                    sender_staff_id=destination.staff_id),
                    out_track_id="customer360_report_" + hashlib.sha256(prefix.encode()).hexdigest()[:32],
                    initial_markdown=normalize_for_card(markdown),
                    **({"mention_targets": report["mention_targets"]} if report.get("mention_targets") else {}))
                await self.api(prefix + "delivery/markdown?accepted=true", lease)
        from .drive_delivery import selected_drive
        drive = selected_drive(self.files) if files and not banked else None
        for index, file in enumerate(files if not banked else []):
            name, content = read_workspace_file(
                root, file["path"], max_bytes=MAX_FILE_BYTES
            )
            if hashlib.sha256(content).hexdigest() != file["sha256"]:
                raise ValueError("Deliverable file changed after verification.")
            if drive:
                stored = await asyncio.to_thread(drive.publish, destination,
                    filename=name.name, content=content, delivery_key=prefix + str(index),
                    source={"kind": "report", "delivery_prefix": prefix,
                            "workspace": str(root), "path": file["path"],
                            "run_id": report.get("run_id"),
                            "delivery_batch_id": report.get("delivery_batch_id")})
                await self._send_part(prefix, lease, str(index),
                                      lambda: drive.send(destination, stored))
            else:
                prepared = self.files.prepare(name.name, content)
                await self._send_part(
                    prefix, lease, str(index),
                    lambda: self.files.send(destination, prepared=prepared, filename=name.name,
                        delivery_key=prefix + str(index), source={"kind": "report", "delivery_prefix": prefix, "workspace": str(root), "run_id": report.get("run_id"), "delivery_batch_id": report.get("delivery_batch_id")}),
                )
        publication = None
        if data.get("table_target"):
            while True:
                # This endpoint uses persisted native idempotency tokens/readback.
                # Retry it independently; never replay a model turn or IM send.
                for delay in (1, 3, None):
                    try:
                        publication = await self.api(prefix + "table-publication", lease)
                        break
                    except IntelligenceClientError as error:
                        if not error.retryable or delay is None:
                            raise
                        await asyncio.sleep(delay)
                if publication.get("complete"):
                    break
                if publication.get("busy"):
                    await asyncio.sleep(2)
            if publication.get("skipped"):
                receipt = "AI Table: no scoped findings; nothing published."
                links = ""
            else:
                counts = {row["status"]: row["count"] for row in publication["counts"]}
                receipt = f"AI Table: {counts.get('verified', 0)} rows verified."
                if counts.get("conflict"):
                    receipt += f" {counts['conflict']} existing rows preserved; conflicts need review."
                if counts.get("unconfirmed"):
                    receipt += f" {counts['unconfirmed']} rows have unconfirmed publication and need review."
                links = "\n".join(f"[Findings — {item['month']}]({item['url']})" for item in publication["links"])
            table_receipt = (receipt + "\n" + links).strip()
            await self._send_part(prefix, lease, "table_receipt", lambda: self.robot.send_markdown(
                destination=destination, title="Customer360 publication", markdown=table_receipt))

        return {"delivered": True, "file_count": len(files), "files": files, "table_publication": publication}


def main():
    if "--health" in sys.argv:
        heartbeat = Path("/tmp/customer360-automation-heartbeat")
        raise SystemExit(
            0
            if heartbeat.exists() and time.time() - float(heartbeat.read_text()) < 90
            else 1
        )
    logging.basicConfig(level=logging.INFO)

    async def serve():
        loop = asyncio.get_running_loop()
        current = asyncio.current_task()
        for signum in (signal.SIGTERM, signal.SIGINT):
            loop.add_signal_handler(signum, current.cancel)
        worker = AutomationWorker(
            AgentSettings.from_env(),
            slots=int(os.environ.get("CUSTOMER360_AUTOMATION_WORKER_SLOTS", "2")),
        )
        try:
            await worker.run()
        except asyncio.CancelledError:
            pass

    asyncio.run(serve())


if __name__ == "__main__":
    main()

"""Portal and trusted-worker endpoints for automations and approved groups."""

from fastapi import Depends, HTTPException, Request, Query
from .automation_models import (
    AutomationAction,
    AutomationDefinition,
    AutomationRunCreate,
    JobLease,
    ClaimedRunState,
    JobProgress,
    JobResult,
)
from .automation_store import AutomationStore
from .group_access import AutomationPermissionUpdate, GroupAccessStore, GroupUpdate
from .models import NotificationDelivery


def register_portal(app, store, identity, resolve):
    groups = GroupAccessStore(store)
    automations = AutomationStore(store)
    from .automation_activity import AutomationActivity
    activity = AutomationActivity(automations)

    def actor(request):
        person = identity(request)
        access = resolve(person)
        if access.get("status") != "active":
            raise HTTPException(403, "Approved access is required.")
        return access["principal_id"], person.corp_id

    def invoke(fn, *args):
        try:
            return fn(*args)
        except PermissionError as e:
            raise HTTPException(403, str(e)) from e
        except KeyError as e:
            raise HTTPException(404, str(e)) from e
        except ValueError as e:
            raise HTTPException(409, str(e)) from e

    @app.get("/access/api/groups")
    def list_groups(request: Request):
        return {"groups": invoke(groups.list_groups, *actor(request))}

    @app.post("/access/api/groups")
    def save_group(value: GroupUpdate, request: Request):
        return invoke(groups.save_group, *actor(request), value)

    @app.get("/access/api/automation-permissions")
    def people(request: Request):
        return {"people": invoke(groups.permission_people, *actor(request))}

    @app.put("/access/api/automation-permissions/{principal}")
    def permission(principal: str, value: AutomationPermissionUpdate, request: Request):
        return invoke(groups.set_permission, *actor(request), principal, value.enabled, value.permission)


    @app.get("/access/api/automations")
    def listing(request: Request):
        return {"automations": invoke(automations.list, *actor(request))}

    @app.post("/access/api/automations")
    def create(value: AutomationDefinition, request: Request):
        return invoke(automations.save, *actor(request), value)


    @app.put("/access/api/automations/{identifier}")
    def update(identifier: str, value: AutomationDefinition, request: Request):
        return invoke(automations.save, *actor(request), value, identifier)

    @app.get("/access/api/automations/{identifier}/changes")
    def changes(identifier: str, request: Request, before: int = Query(default=0, ge=0)):
        return invoke(automations.changes, actor(request)[0], identifier, before)

    @app.post("/access/api/automations/{identifier}/runs")
    def run(identifier: str, value: AutomationRunCreate, request: Request):
        return {
            "run_id": invoke(
                automations.create_run, actor(request)[0], identifier, value.request_key
            )
        }

    @app.get("/access/api/automations/{identifier}/runs")
    def runs(identifier: str, request: Request):
        return {"runs": invoke(automations.runs, actor(request)[0], identifier)}

    @app.post("/access/api/automation-runs/{identifier}/actions")
    def action(identifier: str, value: AutomationAction, request: Request):
        return invoke(automations.action, actor(request)[0], identifier, value.action)

    @app.get("/access/api/automation-runs/{identifier}/reports")
    def reports(identifier: str, request: Request):
        return {"reports": invoke(automations.reports, actor(request)[0], identifier)}

    @app.get("/access/api/automation-runs/{identifier}/queue")
    def queue(identifier: str, request: Request, after: str = Query(default="", max_length=32),
              phase: str = Query(default="", max_length=32), status: str = Query(default="", max_length=32)):
        return invoke(activity.queue, actor(request)[0], identifier, after, phase, status)

    @app.get("/access/api/automation-runs/{identifier}/overview")
    def overview(identifier: str, request: Request):
        return invoke(activity.overview, actor(request)[0], identifier)

    @app.get("/access/api/automation-runs/{identifier}/jobs/{job_id}/result")
    def case_result(identifier: str, job_id: str, request: Request):
        return invoke(activity.result, actor(request)[0], identifier, job_id)

    @app.get("/access/api/automation-runs/{identifier}/jobs/{job_id}/context")
    def case_context(identifier: str, job_id: str, request: Request, after: str = Query(default="", max_length=32)):
        return invoke(activity.case_details, actor(request)[0], identifier, job_id, after)

    @app.get("/access/api/automation-reports/{identifier}/files/{index}")
    def download(identifier: str, index: int, request: Request):
        import os
        from pathlib import Path
        from fastapi.responses import Response

        principal, _ = actor(request)
        report = invoke(automations.report, identifier)
        invoke(automations.get, principal, report["automation_id"])
        invoke(automations.validate_report_access, report, principal)
        files = report["result"]["files"]
        if index < 0 or index >= len(files):
            raise HTTPException(404, "File not found.")
        file = files[index]
        from ..dingtalk_agent.runtime_workspace import resolve_run_directory
        root = resolve_run_directory(
            Path(
                os.environ.get(
                    "CUSTOMER360_AUTOMATION_FILES_ROOT",
                    "/var/lib/customer360-agent/runtime/automations",
                )
            )
            , report["result"]["workspace_id"]
        )
        name, content = invoke(read_workspace_file_checked, root, file)
        from urllib.parse import quote

        return Response(
            content,
            media_type="application/octet-stream",
            headers={
                "Content-Disposition": "attachment; filename*=UTF-8''"
                + quote(name.name),
                "Cache-Control": "no-store",
            },
        )

    @app.get("/access/api/automation-workers")
    def workers(request: Request):
        return {"workers": invoke(automations.workers, actor(request)[0])}


def register_worker(app, store, authenticate):
    service = AutomationStore(store)
    from .automation_chat import ChatIdentity
    from .automation_followup import chat_runs, report_for_chat
    from .automation_progress import AutomationProgress, ProgressReceipt
    progress = AutomationProgress(service)

    def invoke(fn, *args):
        try:
            return fn(*args)
        except PermissionError as e:
            raise HTTPException(403, str(e)) from e
        except (ValueError, KeyError) as e:
            raise HTTPException(400, str(e)) from e

    from .automation_control import ChatTaskControl, control

    @app.post("/internal/v1/automations/chat-control", dependencies=[Depends(authenticate)])
    def chat_control(value: ChatTaskControl):
        return invoke(control, service, value)


    from .chat_delivery import ChatMessages, control as message_control

    @app.post("/internal/v1/messages/chat-control", dependencies=[Depends(authenticate)])
    def chat_messages(value: ChatMessages):
        return invoke(message_control, service, value)


    @app.post("/internal/v1/automations/chat-runs", dependencies=[Depends(authenticate)])
    def chat_context(value: ChatIdentity, after: str = Query(default="", max_length=32)):
        return invoke(chat_runs, service, value, after)

    @app.post("/internal/v1/automations/chat-reports/{report_id}", dependencies=[Depends(authenticate)])
    def chat_report(report_id: str, value: ChatIdentity):
        report = invoke(report_for_chat, service, value, report_id)
        return {"report_id": report_id, "run_id": report["run_id"],
                "instructions": report["definition"]["instructions"], "result": report["result"]}

    @app.post("/internal/v1/automations/progress/claim", dependencies=[Depends(authenticate)])
    def progress_claim():
        return {"card": invoke(progress.claim)}

    @app.post("/internal/v1/automations/progress/{run_id}", dependencies=[Depends(authenticate)])
    def progress_receipt(run_id: str, value: ProgressReceipt):
        invoke(progress.finish, run_id, value)
        return {"status": "recorded"}

    @app.post("/internal/v1/automations/tick", dependencies=[Depends(authenticate)])
    def tick():
        service.tick()
        return {"status": "ok"}


    @app.post("/internal/v1/automations/claim", dependencies=[Depends(authenticate)])
    def claim(worker_id: str, delivery_only: bool = False):
        return {"job": service.claim(worker_id, delivery_only=delivery_only)}

    @app.post(
        "/internal/v1/automations/workers/{worker_id}",
        dependencies=[Depends(authenticate)],
    )
    def status(worker_id: str, metrics: dict):
        service.worker_status(worker_id, metrics)
        return {"status": "ok"}

    @app.post(
        "/internal/v1/automations/jobs/{job_id}/heartbeat",
        dependencies=[Depends(authenticate)],
    )
    def heartbeat(job_id: str, value: JobLease):
        invoke(service.heartbeat, job_id, value.claim_token)
        return {"status": "ok"}

    @app.post("/internal/v1/automations/jobs/{job_id}/run-state", dependencies=[Depends(authenticate)])
    def job_run_state(job_id: str, value: ClaimedRunState):
        return invoke(service.run_state_claim, job_id, value.claim_token, value)

    @app.post("/internal/v1/automations/jobs/{job_id}/progress", dependencies=[Depends(authenticate)])
    def job_progress(job_id: str, value: JobProgress):
        return invoke(service.task_progress, job_id, value.claim_token, value.content)

    @app.post(
        "/internal/v1/automations/jobs/{job_id}/session",
        dependencies=[Depends(authenticate)],
    )
    def session(job_id: str, value: JobLease):
        return invoke(service.session, job_id, value.claim_token)


    @app.post(
        "/internal/v1/automations/jobs/{job_id}/complete",
        dependencies=[Depends(authenticate)],
    )
    def complete(job_id: str, value: JobResult):
        return invoke(service.complete, job_id, value)


    @app.post(
        "/internal/v1/automations/jobs/{job_id}/delivery",
        dependencies=[Depends(authenticate)],
    )
    def delivery(job_id: str, value: JobLease):
        return invoke(service.delivery, job_id, value.claim_token)

    from .card_bank_packages import BankFilesRequest, register_bank_files

    @app.post('/internal/v1/automations/jobs/{job_id}/bank-files', dependencies=[Depends(authenticate)])
    def bank_files(job_id: str, value: BankFilesRequest):
        return invoke(register_bank_files, service, job_id, value)

    @app.post('/internal/v1/automations/jobs/{job_id}/bank-delivery', dependencies=[Depends(authenticate)])
    def bank_delivery(job_id: str, value: JobLease, accepted: bool = False, not_sent: bool = False):
        from .card_bank_delivery import bank_delivery as deliver_bank
        return invoke(deliver_bank, service, job_id, value.claim_token, accepted, not_sent)


    @app.post("/internal/v1/automations/jobs/{job_id}/table-publication", dependencies=[Depends(authenticate)])
    def table_publication(job_id: str, value: JobLease):
        from .automation_tables import AutomationTables
        from .dingtalk_tables import TableApiError
        try:
            return invoke(AutomationTables(service).publish_job, job_id, value.claim_token)
        except TableApiError as error:
            raise HTTPException(503 if error.retryable else 409, str(error)) from None

    @app.post(
        "/internal/v1/automations/jobs/{job_id}/delivery/{part}",
        dependencies=[Depends(authenticate)],
    )
    def delivery_part(job_id: str, part: str, value: JobLease, accepted: bool = False, not_sent: bool = False):
        return invoke(service.delivery_part, job_id, value.claim_token, part, accepted, not_sent)

    @app.post("/internal/v1/automations/notifications/poll", dependencies=[Depends(authenticate)])
    def notifications_poll(limit: int = Query(default=5, ge=1, le=50)):
        return {"notifications": invoke(service.poll_notifications, limit)}

    @app.post("/internal/v1/automations/notifications/{notification_id}/claim", dependencies=[Depends(authenticate)])
    def notification_claim(notification_id: int):
        return invoke(service.claim_notification, notification_id)

    @app.post(
        "/internal/v1/automations/notifications/{notification_id}/delivery",
        dependencies=[Depends(authenticate)],
    )
    def notification_delivery(notification_id: int, value: NotificationDelivery):
        return invoke(
            service.record_automation_notification,
            notification_id,
            value.delivered,
            value.error,
        )


def read_workspace_file_checked(root, file):
    import hashlib
    from customer360.dingtalk_agent.workspace_files import read_workspace_file

    name, content = read_workspace_file(root, file["path"], max_bytes=20 * 1024 * 1024)
    if hashlib.sha256(content).hexdigest() != file["sha256"]:
        raise ValueError("Report file changed after generation.")
    return name, content

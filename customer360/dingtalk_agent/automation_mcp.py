"""Standard MCP chat controls, configured on start/resume without replacing tools."""
from __future__ import annotations

import argparse
import hashlib
import json
import sys
from pathlib import Path

from .dws_connections import load_json, save_json
from .intelligence_client import IntelligenceClient, IntelligenceClientError
from .retrieval_workspace import RetrievalArtifact
from .chat_messages import TOOL as MESSAGES_TOOL


def guidance_for(permissions, *, group=False):
    return ""

GUIDANCE = ""

TOOL = {
    "name": "tasks",
    "description": "Create/manage explicitly requested saved tasks and review runs conversationally. "
                   "Workspace reads/authors task-owned files directly with batched operations; create a disabled draft first. "
                   "Use schema for definition fields; get returns run status, failure reasons, saved work, "
                   "accepted artifacts, delivery receipts and current task-session repair capabilities in one read. Resume hands repair/continuation to that same background session; repair actions are not chat tools. Resume continues failed work by run_id "
                   "without creating another run or losing its session/files. Distribute previews or sends a completed run to selected "
                   "recipients through existing scoped delivery; schema lists recipient roles and scopes. Ordinary analysis stays in chat. "
                   "Report opens an original historical consolidated report by report_id without rerunning or sending. "
                   "Review list finds pending decisions; inspect reads report contents and report_revision; "
                   "revise saves an edited summary with expected_revision before consent; "
                   "approve_go, approve_delivery and reject record consent (reject needs a reason).",
    "inputSchema": {
        "type": "object", "additionalProperties": False,
        "properties": {
            "action": {"type": "string", "enum": ["schema", "list", "get", "save", "run", "resume", "review", "distribute", "workspace", "report"]},
            "report_id": {"type": "string", "description": "report action: original consolidated report ID from application context."},
            "automation_id": {"type": "string"},
            "run_id": {"type": "string"},
            "operations": {"type": "array", "description": "workspace: ordered operations on the actual shared folder. Stops on first error; earlier successes remain. Reads allowed during runs; writes return busy while a manager is active or uncertain.", "items": {
                "type": "object", "additionalProperties": False,
                "properties": {"operation": {"type": "string", "enum": ["list", "read", "write", "remove"]},
                    "path": {"type": "string", "description": "Relative path; empty for root listing. Write creates parent folders."},
                    "content": {"type": "string", "description": "Complete UTF-8 file for write."},
                    "expected_sha256": {"type": "string", "description": "write/remove: hash from read; empty string requires file absent."}},
                "required": ["operation"]}},
            "definition": {"type": "object"},
            "request_key": {"type": "string"},
            "destinations": {"type": "array", "items": {"type": "object", "additionalProperties": False,
                "properties": {"kind": {"type": "string", "enum": ["employee", "group"]},
                               "id": {"type": "string"}}, "required": ["kind", "id"]}},
            "send": {"type": "boolean", "description": "distribute only: false previews counts/scopes, true queues explicitly approved recipients."},
            "expected_revision": {"type": "string", "description": "distribute send=true requires report_revision from preview."},
            "review": {"type": "object", "additionalProperties": False, "properties": {
                "action": {"type": "string", "enum": ["list", "inspect", "revise", "approve_go", "approve_delivery", "reject"]},
                "run_id": {"type": "string"}, "reason": {"type": "string"},
                "summary": {"type": "string", "description": "Revised recipient-facing Markdown; revise only."},
                "expected_revision": {"type": "string", "description": "report_revision from inspect or revise; required for revise; use the reviewed revision for approve_delivery."}}, "required": ["action"]},
        }, "required": ["action"],
    },
}


SKILLS_TOOL = {
    "name": "skills",
    "description": "Read, edit and publish shared analysis skills through the existing registry. "
                   "Requires strategies.manage. Get returns latest draft and published content; history lists revisions. "
                   "Save creates a draft against expected_revision_id (empty for a new skill); publish activates "
                   "the exact saved revision_id when requested. Does not edit task definitions or start runs.",
    "inputSchema": {"type": "object", "additionalProperties": False, "properties": {
        "action": {"type": "string", "enum": ["list", "get", "history", "save", "publish"]},
        "asset_id": {"type": "string"}, "display_name": {"type": "string"},
        "content": {"type": "string", "description": "Complete revised SKILL.md, preserving unrelated content."},
        "expected_revision_id": {"type": "string", "description": "Latest draft revision from get; empty for new skill."},
        "revision_id": {"type": "string", "description": "Exact saved revision to publish."},
    }, "required": ["action"]},
}


def configure(client, access, workspace, private_root, *, requester_staff_id="", runtime_dir=None,
              audit_turn_id=None, background_event=False):
    private_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    digest = hashlib.sha256((access.principal_id + "\0" + str(workspace)).encode()).hexdigest()
    context = private_root / (digest + ".json")
    save_json(context, {"principal_id": access.principal_id, "workspace": str(workspace),
                       "runtime_dir": str(runtime_dir) if runtime_dir is not None else None,
                       "requester_staff_id": requester_staff_id,
                       "permissions": sorted(access.permissions), "group": access.role == "group",
                       "audit_turn_id": audit_turn_id, "background_event": background_event,
                       "base_url": client.base_url, "service_token": client._service_token})
    return {"mcp_servers.customer360_automations": {
        "command": "python3", "args": ["-P", "-m", "customer360.dingtalk_agent.automation_mcp",
                                        "--context", str(context)],
        "cwd": "/app", "env": {},
        "enabled": True, "default_tools_approval_mode": "approve",
        "startup_timeout_sec": 10, "tool_timeout_sec": 120,
    }}


def task_context_path(private_root, workspace_id):
    return private_root / ("task-" + hashlib.sha256(workspace_id.encode()).hexdigest() + ".json")


def prepare_task(client, job, workspace, private_root, *, runtime_dir=None):
    private_root.mkdir(parents=True, exist_ok=True, mode=0o700)
    context = task_context_path(private_root, job["run_id"])
    save_json(context, {"mode": "task", "workspace": str(workspace),
        "runtime_dir": str(runtime_dir) if runtime_dir else None,
        "job_id": job["job_id"], "claim_token": job["claim_token"],
        "base_url": client.base_url, "service_token": client._service_token})
    return context


def task_config(private_root, workspace_id):
    context = task_context_path(private_root, workspace_id)
    if not context.is_file():
        raise ValueError("The task's trusted MCP context is unavailable.")
    return {"mcp_servers.customer360_task": {
        "command": "python3", "args": ["-P", "-m", "customer360.dingtalk_agent.automation_mcp", "--context", str(context)],
        "cwd": "/app", "env": {}, "enabled": True,
        "default_tools_approval_mode": "approve", "startup_timeout_sec": 10, "tool_timeout_sec": 120,
    }}


class AutomationMcp:
    def __init__(self, context):
        self.context = context

    def tools(self):
        context = load_json(self.context)
        mode = context.get("mode")
        if mode == "task":
            from .automation_worker import RUN_STATE_TOOL
            return [RUN_STATE_TOOL]
        from copy import deepcopy
        permissions = set(context.get("permissions", []))
        tools = []
        if "customers.read" in permissions:
            task = deepcopy(TOOL)
            if "automations.schedule" not in permissions:
                task["description"] = "Manage explicitly requested manual background tasks. " + task["description"]
                task["inputSchema"]["properties"]["definition"] = {
                    "type": "object", "properties": {"trigger": {"type": "string", "enum": ["manual"]}}}
            if context.get("group"):
                task["inputSchema"]["properties"]["action"]["enum"] = [
                    a for a in task["inputSchema"]["properties"]["action"]["enum"] if a not in {"review", "distribute"}]
                for key in ("review", "destinations", "send"):
                    task["inputSchema"]["properties"].pop(key, None)
            tools.append(task)
        if "strategies.manage" in permissions:
            tools.append(SKILLS_TOOL)
        message = deepcopy(MESSAGES_TOOL)
        if 'automations.schedule' in permissions:
            from .card_bank import BANK_GUIDANCE, bank_schema, team_bank_schema
            message['description'] += ' ' + BANK_GUIDANCE
            message['inputSchema']['properties']['reports']['items']['properties']['personal_bank'] = bank_schema()
            message['inputSchema']['properties']['reports']['items']['properties']['team_bank'] = team_bank_schema()
        if context.get("group") or "customers.read" not in permissions:
            from .chat_messages import RECEIVED_PROPERTIES
            message["description"] = "Read earlier accepted messages addressed to this conversation. Receiving does not grant control of the sender's tasks."
            message["inputSchema"] = {"type": "object", "additionalProperties": False,
                                      "properties": RECEIVED_PROPERTIES, "required": ["action"]}
        tools.append(message)
        return tools

    def execute(self, arguments, *, name="tasks"):
        tool = next((tool for tool in self.tools() if tool["name"] == name), None)
        if tool is None:
            raise ValueError("Unknown chat control.")
        if not isinstance(arguments, dict) or set(arguments) - set(tool["inputSchema"]["properties"]):
            raise ValueError("Use the advertised task fields; identity is fixed by the application.")
        value = load_json(self.context)
        client = IntelligenceClient(base_url=value["base_url"], service_token=value["service_token"])
        if value.get("mode") == "task":
            endpoint = "/run-state"
            result = client._request("POST", "/internal/v1/automations/jobs/" + value["job_id"] + endpoint,
                service=True, payload={**arguments, "claim_token": value["claim_token"]})
            if result.get("history_report") and value.get("runtime_dir"):
                from .automation_followup import copy_report_files
                result["history_report"] = copy_report_files(
                    Path(value["workspace"]), value["runtime_dir"], result["history_report"])
            if len(json.dumps(result, ensure_ascii=False)) > 16000:
                artifact = RetrievalArtifact(Path(value["workspace"]), "run-state")
                with artifact.write():
                    artifact.append(result)
                return {"complete_result_file": artifact.manifest(),
                        "instruction": "Read the full result; use next_cursor to retrieve any remaining findings."}
            return result
        result = client._request("POST", "/internal/v1/" + ({"skills": "skills", "messages": "messages"}.get(name, "automations")) + "/chat-control", service=True,
                                 payload={**arguments, "principal_id": value["principal_id"],
                                          "audit_turn_id": value.get("audit_turn_id"),
                                          "background_event": value.get("background_event", False),
                                          "requester_staff_id": value["requester_staff_id"]})
        if result.get("result", {}).get("files") and arguments.get("action") == "report":
            from .automation_followup import copy_report_files
            result["result"] = copy_report_files(Path(value["workspace"]), value["runtime_dir"], result["result"])
        if result.get("report", {}).get("files"):
            from .automation_followup import copy_report_files
            if not value.get("runtime_dir"):
                raise ValueError("The authorized report workspace is not configured.")
            result["report"] = copy_report_files(Path(value["workspace"]), value["runtime_dir"], result["report"])
        if value.get("runtime_dir"):
            from .automation_followup import copy_report_files, report_reference
            for received in result.get("received_reports", []):
                received["report"] = (copy_report_files(Path(value["workspace"]), value["runtime_dir"], received["report"])
                    if arguments.get("delivery_id") else report_reference(received["report"],
                        {"tool": "messages", "action": "received", "delivery_id": received["job_id"],
                         **({"as_of": arguments["as_of"]} if arguments.get("as_of") else {})}))
            for run in result.get("runs", []):
                for recipient in run.get("recipient_reports", []):
                    if recipient.get("report"):
                        recipient["report"] = (copy_report_files(Path(value["workspace"]), value["runtime_dir"], recipient["report"])
                            if arguments.get("run_id") == run.get("run_id") else report_reference(recipient["report"],
                                {"tool": "tasks", "action": "get", "automation_id": arguments.get("automation_id"), "run_id": run.get("run_id")}))
        # Large definitions/summaries stay complete and quickly readable in the workspace.
        if len(json.dumps(result, ensure_ascii=False)) > 16000:
            artifact = RetrievalArtifact(Path(value["workspace"]), "skill-control" if name == "skills" else "automation-control")
            with artifact.write():
                artifact.append(result)
            return {"complete_result_file": artifact.manifest(),
                    "instruction": "Read the complete result before concluding or approving."}
        return result

    def handle(self, message):
        method = message.get("method")
        if method == "initialize":
            return {"protocolVersion": "2024-11-05", "capabilities": {"tools": {}},
                    "serverInfo": {"name": "customer360-automations", "version": "1"}}
        if method == "ping":
            return {}
        if method == "tools/list":
            return {"tools": self.tools()}
        if method == "tools/call":
            try:
                result = self.execute(message["params"].get("arguments", {}),
                                      name=message.get("params", {}).get("name"))
                return {"content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}]}
            except (ValueError, IntelligenceClientError) as error:
                return {"content": [{"type": "text", "text": str(error)}], "isError": True}
        raise ValueError("Unknown MCP method.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--context", type=Path, required=True)
    server = AutomationMcp(parser.parse_args().context)
    for line in sys.stdin:
        try:
            message = json.loads(line)
        except ValueError:
            continue
        if not isinstance(message, dict) or "id" not in message:
            continue
        response = {"jsonrpc": "2.0", "id": message["id"]}
        try:
            response["result"] = server.handle(message)
        except ValueError:
            response["error"] = {"code": -32601, "message": "Unknown MCP method."}
        except Exception:
            response["error"] = {"code": -32603, "message": "Task control unavailable; no replay was attempted."}
        print(json.dumps(response, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()

"""Model-facing batch messages from the current direct chat."""
from .detail_panels import PANEL_GUIDANCE, panel_schema

TOOL = {
    "name": "messages",
    "description": (
        "Prepare or queue AI-authored Markdown and files to approved employees/groups directly from this chat. "
        "No task or run is needed. With no arguments, list recipient identities and scopes. "
        "Pass a stable request_key and reports array; send=false previews, send=true queues authorized delivery. "
        "An explicit employee request to send is consent; do not require another approval. "
        "Call with only request_key to inspect receipts. Reuse the key after an uncertain response; "
        "never create a new key just to retry. Accepted means platform acceptance, not a read receipt."
    ),
    "inputSchema": {
        "type": "object", "additionalProperties": False,
        "properties": {
            "request_key": {"type": "string", "description": "Stable identifier for this intended batch; reuse on retries."},
            "send": {"type": "boolean", "default": False},
            "reports": {"type": "array", "items": {
                "type": "object", "additionalProperties": False,
                "properties": {
                    "destination": {"type": "object", "additionalProperties": False,
                        "properties": {"kind": {"type": "string", "enum": ["employee", "group"]},
                                       "id": {"type": "string"}}, "required": ["kind", "id"]},
                    "markdown": {"type": "string", "description": "Your complete recipient-specific DingTalk card content."},
                    "record_ids": {"type": "array", "items": {"type": "string"},
                        "description": "Every customer included in this message or any attachment. Empty for non-customer messages. Never omit customers to bypass scope checks."},
                    "files": {"type": "array", "items": {
                        "type": "object", "additionalProperties": False,
                        "properties": {"path": {"type": "string", "description": "Finished file in this chat workspace."},
                                       "sha256": {"type": "string"}}, "required": ["path", "sha256"]}},
                }, "required": ["destination", "markdown", "record_ids"],
            }},
        },
    },
}

TOOL['description'] += ' ' + PANEL_GUIDANCE
TOOL['inputSchema']['properties']['reports']['items']['properties']['detail_panels'] = panel_schema()

GUIDANCE = ""
GUIDANCE += "\n## DingTalk side-panel presentation\n" + PANEL_GUIDANCE + "\n"


RECEIVED_PROPERTIES = {
    "action": {"type": "string", "enum": ["received"], "description": "Read messages already delivered to this conversation."},
    "delivery_id": {"type": "string", "description": "job_id from the received index; never another recipient's ID."},
    "as_of": {"type": "string", "description": "UTC ISO snapshot cutoff; use the supplied cutoff for a follow-up about earlier messages."},
    "before": {"type": "string", "description": "next_received_cursor.before for the older page."},
    "before_id": {"type": "string", "description": "next_received_cursor.before_id; use with before."},
}
TOOL["inputSchema"]["properties"].update(RECEIVED_PROPERTIES)
TOOL["description"] += (" action=received reads accepted messages addressed to THIS conversation, including "
    "automation reports, without managing the sender's automation. Use delivery_id to read the original "
    "or before/before_id from next_received_cursor to page older deliveries. Never combine reading with send fields.")

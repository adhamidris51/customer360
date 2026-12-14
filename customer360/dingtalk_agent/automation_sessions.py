"""Map run-scoped records to an optional persistent automation conversation.

The existing API serializes managers per automation. Files, tokens and delivery
receipts remain run-scoped; this module only reuses the native conversation.
"""
from __future__ import annotations

import json


def fixed_key(job):
    definition = job.get("definition") or {}
    if definition.get("session_mode", "per_run") != "fixed":
        return None
    source = definition.get("session_source_run_id") or "default"
    return f"automation:fixed:{job['automation_id']}:{source}"


def copy_session(state, session, target):
    state.save_codex_session(conversation_id=target, thread_id=session.thread_id,
                             tool_contract_hash=session.tool_contract_hash,
                             instructions_hash=session.instructions_hash)
    state.acknowledge_guidance(conversation_id=target, thread_id=session.thread_id,
                              instructions_hash=session.instructions_hash,
                              manifest=json.loads(session.guidance_manifest or "{}"))


def prepare_session(state, job, conversation):
    key = fixed_key(job)
    if key is None:
        return None
    current = state.active_codex_session(conversation_id=conversation, ttl_seconds=0)
    if current is not None:
        return current.thread_id  # Retries/consolidation never follow a newer setting.
    session = state.active_codex_session(conversation_id=key, ttl_seconds=0)
    if session is None:
        source = job["definition"].get("session_source_run_id")
        if source:
            session = state.active_codex_session(
                conversation_id="automation:task:" + source, ttl_seconds=0)
            if session is None:
                raise ValueError("The selected fixed session is unavailable; no replacement session was started.")
            copy_session(state, session, key)
    if session is None:
        return None  # First run establishes the fixed session through normal start.
    copy_session(state, session, conversation)
    return session.thread_id


def remember_session(state, job, conversation):
    key = fixed_key(job)
    if key is None:
        return
    session = state.active_codex_session(conversation_id=conversation, ttl_seconds=0)
    if session is None:
        return
    previous = state.active_codex_session(conversation_id=key, ttl_seconds=0)
    if previous and previous.thread_id != session.thread_id:
        raise ValueError("Fixed-session mapping changed; refusing to replace it.")
    copy_session(state, session, key)

"""Lossless serving representation and deterministic text rendering."""
from collections.abc import Mapping


def transcript_text(value: Mapping) -> str | None:
    segments = value.get("segments")
    if not isinstance(segments, list):
        return None
    lines = []
    for item in segments:
        if not isinstance(item, Mapping):
            continue
        text = str(item.get("text") or "").strip()
        if not text:
            continue
        role = str(item.get("speaker_role") or item.get("speaker") or "Speaker")
        start = item.get("start") if item.get("start") is not None else item.get("start_time")
        prefix = f"[{start}] " if start is not None else ""
        lines.append(f"{prefix}{role}: {text}")
    return "\n".join(lines) or None


def serving_transcript(version_id, text, payload):
    if not text and not payload:
        return None
    result = {"version_id": version_id, "payload": payload}
    result["representation"] = "text_and_payload" if payload and text else "text" if text else "payload"
    result["text"] = text
    return result

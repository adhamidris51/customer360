"""Progress transport is independent of native model execution and its heartbeat."""

import asyncio
import hashlib
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from zoneinfo import ZoneInfo

LOGGER = logging.getLogger(__name__)


def _plain(value):
    value = str(value).replace("\n", " ")
    for character in "\\`*_{}[]<>()#!|":
        value = value.replace(character, "\\" + character)
    return value


def _local_time(value, zone, pattern="%d %b %Y, %H:%M"):
    moment = datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    return moment.astimezone(ZoneInfo(zone)).strftime(pattern)


def progress_markdown(card, access_url):
    url = str(access_url).split("#", 1)[0] + "#automation=" + card["automation_id"] + "&run=" + card["run_id"]
    # The name is user-authored plain text, never a Markdown link/mention.
    name = _plain(card["name"])
    zone = card.get("timezone", "UTC")
    summary = card.get("summary") or {}
    status = "⏸ Paused" if card["paused"] else {
        "pending": "🕓 Pending", "running": "🟢 Running in background",
        "waiting_for_data": "⏳ Waiting for data", "completed": "✅ Completed", "failed": "🔴 Failed",
        "awaiting_review": "🕓 Awaiting review", "cancelled": "Cancelled",
    }.get(card["status"], card["status"].replace("_", " ").capitalize())
    details = [f"**{name}**", status]
    if card.get("created_at"):
        details.append(f"Started: {_local_time(card['created_at'], zone)} · {_plain(zone)}")
    population = card.get("population")
    if population is not None:
        details.append(f"Selected population: **{population['total']:,} {population['unit']}**.")
    elif card["status"] in {"pending", "running"}:
        details.append("Population: being determined.")
    details.append(f"Saved findings: **{int(summary.get('findings') or 0):,}** across "
                   f"**{int(summary.get('records') or 0):,}** customers.")
    progress = card.get("progress_counters") or {}
    if progress.get("counters"):
        lines = ["Agent-reported progress:"]
        for counter in progress["counters"]:
            value = f"{counter['value']:,}"
            if counter.get("target") is not None:
                value += f"/{counter['target']:,}"
            lines.append(f"{_plain(counter['label'])}: **{value}**")
        if progress.get("updated_at"):
            lines.append("Last reported: " + _local_time(progress["updated_at"], zone))
        details.append("\n".join(lines))
    details.append(f"[Run details]({url})")
    return "\n\n".join(details)


async def publish_progress(api, cards, access_url):
    response = await api("progress/claim")
    card = response.get("card")
    if not card:
        return False
    delivered = not card["create"]
    error = None
    markdown = progress_markdown(card, access_url)
    fingerprint = hashlib.sha256(markdown.encode()).hexdigest()
    unchanged = delivered and fingerprint == card.get("content_hash")
    try:
        if card["create"]:
            await cards.start(SimpleNamespace(**card), out_track_id=card["out_track_id"])
            delivered = True
        # Static card replacement supports resumed/retried runs without a new message.
        if not unchanged:
            # This is a complete status snapshot, not model text being streamed.
            await cards.update_status(card["out_track_id"], markdown)
    except Exception as exc:
        error = type(exc).__name__ + ": " + str(exc)
        LOGGER.warning("Automation progress card could not be confirmed: %s", type(exc).__name__)
    await api("progress/" + card["run_id"], {
        "claim_token": card["claim_token"], "delivered": delivered, "updated": error is None and not unchanged,
        "unchanged": unchanged, "content_hash": fingerprint,
        "state": card["current_state"],
        "error": error[:2000] if error else None,
    })
    return True


async def progress_loop(api, cards, access_url):
    while True:
        try:
            if await publish_progress(api, cards, access_url):
                continue
        except Exception:
            LOGGER.exception("Automation progress polling failed; analysis continues independently")
        await asyncio.sleep(5)

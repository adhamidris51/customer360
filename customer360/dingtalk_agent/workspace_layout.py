"""One dated layout for trusted file producers and model working instructions."""

from datetime import datetime
from zoneinfo import ZoneInfo


def dated_folder(area: str, *, at: datetime | None = None) -> tuple[str, ...]:
    if area not in {"retrievals", "work", "deliverables", "uploads"}:
        raise ValueError("Unknown workspace area.")
    when = at or datetime.now(ZoneInfo("UTC"))
    return (
        *when.astimezone(ZoneInfo("UTC")).strftime("%Y/%m/%d").split("/"),
        area,
    )

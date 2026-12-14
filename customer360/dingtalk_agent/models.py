from __future__ import annotations

from dataclasses import dataclass


@dataclass(frozen=True)
class StructuredReply:
    title: str
    markdown: str

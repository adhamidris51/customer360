"""Trusted transport identity for reading prior chat run results."""

from datetime import datetime
from pydantic import Field
from .models import StrictModel


class ChatIdentity(StrictModel):
    corp_id: str = Field(min_length=1, max_length=255)
    staff_id: str = Field(min_length=1, max_length=255)
    conversation_id: str = Field(min_length=1, max_length=255)
    conversation_type: str = Field(pattern="^[12]$")

    as_of: datetime | None = None

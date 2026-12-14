"""Public Jev inputs and catalog; no qualification rules or automatic evaluations."""
from __future__ import annotations

from datetime import datetime
from typing import Annotated, Literal

from pydantic import Field, model_validator

from .models import StrictModel


MODEL = "jev-1.13.0"


class Question(StrictModel):
    type: Literal["noul", "choice", "score"]
    instructions: str | dict | list
    criteria: dict | list | None = None

    @model_validator(mode="after")
    def rubric(self):
        if not self.instructions:
            raise ValueError("Each question needs self-contained instructions; its ID is not a prompt.")
        if self.type == "choice" and (not isinstance(self.criteria, dict) or not 1 <= len(self.criteria) <= 255):
            raise ValueError("choice requires 1–255 named criteria.")
        if self.type == "score" and (not isinstance(self.criteria, list) or not 2 <= len(self.criteria) <= 10):
            raise ValueError("score requires 2–10 ordered criteria.")
        if self.type == "noul" and self.criteria is not None:
            if not isinstance(self.criteria, dict) or set(self.criteria) - {"true", "false"}:
                raise ValueError("noul criteria may describe true and false only.")
        return self


class CallsSource(StrictModel):
    type: Literal["calls"]
    call_ids: list[str] = Field(min_length=1, max_length=200)


class CustomerSource(StrictModel):
    type: Literal["customer"]
    record_id: str = Field(pattern=r"^[0-9]{5,20}$")
    calls_from: datetime
    calls_until: datetime
    customer_fields: list[str] = Field(default_factory=list, max_length=80)

    @model_validator(mode="after")
    def window(self):
        if not self.calls_from.tzinfo or not self.calls_until.tzinfo:
            raise ValueError("Use timezone-aware call dates.")
        if self.calls_from >= self.calls_until:
            raise ValueError("calls_from must precede calls_until (exclusive).")
        if {"source_data", "payload"}.intersection(self.customer_fields):
            raise ValueError("Select specific customer fields, not the complete history payload.")
        return self


class TextSource(StrictModel):
    type: Literal["text"]
    text: str = Field(min_length=1)


class Item(StrictModel):
    id: str = Field(min_length=1, max_length=100)
    source: Annotated[CallsSource | CustomerSource | TextSource, Field(discriminator="type")]
    context: str | dict | list | None = None


class EvaluateRequest(StrictModel):
    items: list[Item] = Field(min_length=1, max_length=20)
    questions: dict[str, Question] = Field(min_length=1)
    question_version: str = Field(min_length=1, max_length=100)
    retry_uncertain: bool = False

    @model_validator(mode="after")
    def unique_items(self):
        if len({item.id for item in self.items}) != len(self.items):
            raise ValueError("Item IDs must be unique within the batch.")
        return self


GUIDANCE = "Evaluate text or authorized records with the configured provider."

def tool_contract():
    return {"name": "jev_evaluate", "description": GUIDANCE,
            "inputSchema": EvaluateRequest.model_json_schema()}

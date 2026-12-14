from __future__ import annotations

from dataclasses import dataclass
from typing import Mapping
@dataclass(frozen=True)
class FieldSpec:
    key: str
    value_type: str
    column: str | None = None
    expression: str | None = None
    filterable: bool = True
    sortable: bool = True
    aggregatable: bool = False
    label: str = ""
    description: str = ""

    @property
    def dynamic(self) -> bool:
        return self.column is None and self.expression is None


EVENT_TIME_SEMANTICS = "UTC"
EVENT_MEANINGS = {}
from .routing import responsibility_sql
def fields(names, **types):
    result = {}
    for name in names.split():
        kind = types.get(name, "text")
        result[name] = FieldSpec(name,kind,column=name,filterable=kind!="json",sortable=kind!="json",aggregatable=kind=="number")
    return result

CORE_FIELDS = {
    "customers": {
        **fields("record_id display_name primary_owner secondary_owner primary_owner_team secondary_owner_team updated_at",updated_at="timestamp"),
        "source_data":FieldSpec("source_data","json",column="data_payload",filterable=False,sortable=False),
        "delivery_route":FieldSpec("delivery_route","text",expression=responsibility_sql())
    },
    "calls":{
        **fields("record_id call_id occurred_at agent_id agent_name team_name department region duration_seconds answer_status transcript_updated_at",transcript_updated_at="timestamp",occurred_at="timestamp",duration_seconds="number"),
        "transcript_available":FieldSpec("transcript_available","boolean",expression="(e.transcript_version_id IS NOT NULL)"),
        **{k:FieldSpec(k,t,expression=f"(SELECT t.{k} FROM call_transcripts t WHERE t.call_id=e.call_id AND t.transcript_version_id=e.transcript_version_id)",sortable=False,filterable=False)
           for k,t in [("transcript_text","text"),("transcript_payload","json")]}
    },
    "events":fields("record_id event_id event_type occurred_at occurred_value occurred_precision occurred_sort_at payload",occurred_at="timestamp",occurred_sort_at="timestamp",payload="json")
}
ENTITY_TABLES = {
    "customers": ("customers", "record_id"),
    "calls": ("calls", "call_id"),
    "events": ("customer_events", "event_id"),
}


def merged_catalog(
    entity: str, dynamic: Mapping[str, FieldSpec]
) -> dict[str, FieldSpec]:
    return {**CORE_FIELDS[entity], **dynamic}


def describe_catalog(dynamic: Mapping[str, Mapping[str, FieldSpec]],
                     entities: list[str]) -> dict[str, object]:
    return {
        "entities": {
            entity: [{"field": spec.key, "type": spec.value_type,
                      "label": spec.label, "description": spec.description,
                      "filterable": spec.filterable, "sortable": spec.sortable,
                      "aggregatable": spec.aggregatable}
                     for spec in merged_catalog(entity, dynamic.get(entity, {})).values()]
            for entity in entities
        },
        "relationships": "Join customers, calls and events by record_id. Call bodies use call_id.",
        "event_meanings": EVENT_MEANINGS if "events" in entities else {},
    }

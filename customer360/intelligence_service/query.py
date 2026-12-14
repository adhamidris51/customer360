from __future__ import annotations

import base64
import hashlib
import json
import re
from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta
from typing import Any, Mapping, Sequence

from .access import AccessGrant
from .catalog import ENTITY_TABLES, FieldSpec, merged_catalog
from .models import FilterCondition, MetricSpec, QueryRequest


class QueryContractError(ValueError):
    pass


@dataclass(frozen=True)
class CompiledQuery:
    statement: str
    parameters: tuple[object, ...]
    output_fields: tuple[str, ...]
    page_size: int
    offset: int
    json_fields: tuple[str, ...] = ()
    reference_month: str | None = None
    detail_statement: str | None = None
    detail_parameters: tuple[object, ...] = ()
    snapshot: dict[str, object] | None = None


@dataclass(frozen=True)
class QueryPage:
    rows: tuple[dict[str, object], ...]
    has_more: bool
    next_cursor: str | None
    snapshot: dict[str, object] | None = None


class QueryCompiler:
    """Compile the allow-listed analytics contract directly for MySQL 8."""

    def __init__(
        self,
        dynamic_catalog: Mapping[str, Mapping[str, FieldSpec]],
        *,
        default_page_size: int,
        max_page_size: int,
    ) -> None:
        self.dynamic_catalog = {
            entity: dict(fields) for entity, fields in dynamic_catalog.items()
        }
        self.default_page_size = default_page_size
        self.max_page_size = max_page_size

    def compile(self, request: QueryRequest, access: AccessGrant, *,
                shared_snapshots: bool = False, all_rows: bool = False,
                defer_payloads: bool = False, snapshot: Mapping | None = None) -> CompiledQuery:
        access.require("analytics.query")
        access.require(f"{request.entity}.read")
        catalog = merged_catalog(
            request.entity, self.dynamic_catalog.get(request.entity, {})
        )
        historical_table = None
        offset = cursor_offset(request)
        table, identity = ENTITY_TABLES[request.entity]
        where_parameters = []
        where = self._access_clause(request.entity, access, where_parameters)
        for condition in request.filters:
            where.append(
                self._filter_clause(
                    request.entity, identity, catalog, condition, where_parameters
                )
            )
        if request.timeframe is not None:
            field = self._field(catalog, request.timeframe.field, filterable=True)
            if field.value_type not in {"date", "timestamp"}:
                raise QueryContractError("timeframe field must be a date or timestamp")
            expression = self._field_expression(
                request.entity, identity, field, where_parameters
            )
            if request.timeframe.start is not None:
                where.append(f"{expression} >= %s")
                where_parameters.append(request.timeframe.start)
            if request.timeframe.end is not None:
                if (
                    field.value_type == "timestamp"
                    and isinstance(request.timeframe.end, date)
                    and not isinstance(request.timeframe.end, datetime)
                ):
                    where.append(f"{expression} < %s")
                    where_parameters.append(request.timeframe.end + timedelta(days=1))
                else:
                    where.append(f"{expression} <= %s")
                    where_parameters.append(request.timeframe.end)

        page_size = request.page_size or self.default_page_size
        if page_size > self.max_page_size:
            raise QueryContractError(
                f"page_size exceeds the configured maximum of {self.max_page_size}"
            )
        if request.metrics or request.group_by:
            compiled = self._compile_aggregation(
                request,
                catalog,
                table,
                identity,
                where,
                where_parameters,
                page_size,
                offset,
                table_expression=historical_table,
            )
        else:
            compiled = self._compile_rows(
                request, catalog, table, identity, where, where_parameters, page_size, offset,
                defer_payloads=defer_payloads and not historical_table, table_expression=historical_table,
            )
        if all_rows:
            # MySQL's unsigned maximum means
            # all remaining rows; it does not change the public page-size bound.
            compiled = replace(compiled, parameters=(*compiled.parameters[:-2],
                                                      18446744073709551615, compiled.offset))
        return compiled

    def _compile_rows(
        self,
        request: QueryRequest,
        catalog: Mapping[str, FieldSpec],
        table: str,
        identity: str,
        where: list[str],
        where_parameters: list[object],
        page_size: int,
        offset: int,
        *, defer_payloads: bool = False,
        table_expression: str | None = None,
    ) -> CompiledQuery:
        requested = request.fields or list(_default_fields(request.entity))
        selections: list[str] = []
        selection_parameters: list[object] = []
        for key in requested:
            field = self._field(catalog, key)
            expression = self._field_expression(
                request.entity, identity, field, selection_parameters
            )
            selections.append(f"{expression} AS {_ident(key)}")

        ordering: list[str] = []
        ordering_parameters: list[object] = []
        ordered_fields: set[str] = set()
        for item in request.sort:
            field = self._field(catalog, item.field, sortable=True)
            null_expression = self._field_expression(
                request.entity, identity, field, ordering_parameters
            )
            value_expression = self._field_expression(
                request.entity, identity, field, ordering_parameters
            )
            ordering.append(f"({null_expression} IS NULL) ASC")
            ordering.append(f"{value_expression} {item.direction.upper()}")
            ordered_fields.add(item.field)
        if identity not in ordered_fields:
            ordering.append(f"e.{_ident(identity)} ASC")

        statement = (
            f"SELECT {', '.join(selections)} FROM {table_expression or _ident(table)} AS e "
            f"WHERE {' AND '.join(where or ['TRUE'])} "
            f"ORDER BY {', '.join(ordering)} LIMIT %s OFFSET %s"
        )
        parameters = [
            *selection_parameters,
            *where_parameters,
            *ordering_parameters,
            page_size + 1,
            offset,
        ]
        detail_statement = None
        detail_parameters = ()
        if defer_payloads and any(catalog[key].value_type == "json" or
                                  key == "transcript_text" for key in requested):
            # Sort/filter only identities and ordering expressions. Large payloads
            # are fetched afterwards by primary key in this same database snapshot.
            # An outer JOIN/ORDER BY can make MySQL filesort the large values again.
            detail_statement = (
                f"SELECT {', '.join(selections)} FROM {table_expression or _ident(table)} AS e "
                f"WHERE e.{_ident(identity)}=%s"
            )
            detail_parameters = tuple(selection_parameters)
            statement = (
                f"SELECT e.{_ident(identity)} AS retrieval_identity FROM {table_expression or _ident(table)} AS e "
                f"WHERE {' AND '.join(where or ['TRUE'])} "
                f"ORDER BY {', '.join(ordering)} LIMIT %s OFFSET %s"
            )
            parameters = [*where_parameters, *ordering_parameters, page_size + 1, offset]
        return CompiledQuery(
            statement,
            tuple(parameters),
            tuple(requested),
            page_size,
            offset,
            tuple(key for key in requested if catalog[key].value_type == "json"),
            detail_statement=detail_statement,
            detail_parameters=detail_parameters,
        )

    def _compile_aggregation(
        self,
        request: QueryRequest,
        catalog: Mapping[str, FieldSpec],
        table: str,
        identity: str,
        where: list[str],
        where_parameters: list[object],
        page_size: int,
        offset: int,
        table_expression: str | None = None,
    ) -> CompiledQuery:
        if request.fields:
            raise QueryContractError(
                "fields cannot be combined with metrics or group_by; use group_by "
                "for result dimensions"
            )
        group_expressions: list[str] = []
        selections: list[str] = []
        selection_parameters: list[object] = []
        output: list[str] = []
        for key in request.group_by:
            field = self._field(catalog, key)
            expression = self._field_expression(
                request.entity, identity, field, selection_parameters
            )
            group_expressions.append(expression)
            selections.append(f"{expression} AS {_ident(key)}")
            output.append(key)

        metrics = request.metrics or [MetricSpec(function="count")]
        for index, metric in enumerate(metrics, start=1):
            alias = metric.alias or _metric_alias(metric, index)
            selections.append(
                self._metric_expression(
                    request.entity,
                    identity,
                    catalog,
                    metric,
                    selection_parameters,
                )
                + f" AS {_ident(alias)}"
            )
            output.append(alias)
        if len(output) != len(set(output)):
            raise QueryContractError(
                "group fields and metric aliases must have unique result names"
            )

        grouping = ""
        if group_expressions:
            grouping = " GROUP BY " + ", ".join(
                str(index) for index in range(1, len(group_expressions) + 1)
            )
        ordering: list[str] = []
        for item in request.sort:
            if item.field not in output:
                raise QueryContractError(
                    "Aggregated sort fields must be a group field or metric alias: "
                    + item.field
                )
            field_name = _ident(item.field)
            ordering.extend(
                [f"({field_name} IS NULL) ASC", f"{field_name} {item.direction.upper()}"]
            )
        if not ordering:
            ordering.extend(f"{_ident(key)} ASC" for key in request.group_by)
        order_clause = " ORDER BY " + ", ".join(ordering) if ordering else ""
        statement = (
            f"SELECT {', '.join(selections)} FROM {table_expression or _ident(table)} AS e "
            f"WHERE {' AND '.join(where or ['TRUE'])}{grouping}{order_clause} "
            "LIMIT %s OFFSET %s"
        )
        parameters = [
            *selection_parameters,
            *where_parameters,
            page_size + 1,
            offset,
        ]
        return CompiledQuery(
            statement,
            tuple(parameters),
            tuple(output),
            page_size,
            offset,
            tuple(key for key in request.group_by if catalog[key].value_type == "json"),
        )

    def _metric_expression(
        self,
        entity: str,
        identity: str,
        catalog: Mapping[str, FieldSpec],
        metric: MetricSpec,
        parameters: list[object],
    ) -> str:
        if metric.function == "count" and not metric.field:
            return "COUNT(*)"
        assert metric.field is not None
        field = self._field(catalog, metric.field)
        if metric.function in {"sum", "avg"} and (
            field.value_type != "number" or not field.aggregatable
        ):
            raise QueryContractError(
                f"{metric.function} requires an aggregatable number field"
            )
        expression = self._field_expression(entity, identity, field, parameters)
        function = {
            "count": "COUNT",
            "count_distinct": "COUNT",
            "sum": "SUM",
            "avg": "AVG",
            "min": "MIN",
            "max": "MAX",
        }[metric.function]
        if metric.function == "count_distinct":
            return f"COUNT(DISTINCT {expression})"
        return f"{function}({expression})"

    def _filter_clause(
        self,
        entity: str,
        identity: str,
        catalog: Mapping[str, FieldSpec],
        condition: FilterCondition,
        parameters: list[object],
    ) -> str:
        field = self._field(catalog, condition.field, filterable=True)
        if field.dynamic:
            value_column = _dimension_value_column(field.value_type)
            parameters.extend((entity, field.key))
            if condition.operator == "is_null":
                predicate = "NOT EXISTS" if condition.value is not False else "EXISTS"
                return (
                    f"{predicate} (SELECT 1 FROM entity_dimensions d "
                    "WHERE d.entity_type=%s AND d.field_key=%s "
                    f"AND d.entity_id=e.{_ident(identity)} "
                    f"AND d.{_ident(value_column)} IS NOT NULL)"
                )
            comparison, values = _comparison(
                field,
                condition.operator,
                condition.value,
                expression=f"d.{_ident(value_column)}",
            )
            parameters.extend(values)
            return (
                "EXISTS (SELECT 1 FROM entity_dimensions d "
                "WHERE d.entity_type=%s AND d.field_key=%s "
                f"AND d.entity_id=e.{_ident(identity)} AND {comparison})"
            )
        expression = self._field_expression(entity, identity, field, parameters)
        if condition.operator == "is_null":
            return f"{expression} IS {'NULL' if condition.value is not False else 'NOT NULL'}"
        value = condition.value
        comparison, values = _comparison(
            field, condition.operator, value, expression=expression
        )
        parameters.extend(values)
        return comparison

    def _field_expression(
        self,
        entity: str,
        identity: str,
        field: FieldSpec,
        parameters: list[object],
    ) -> str:
        if field.column:
            return f"e.{_ident(field.column)}"
        if field.expression:
            return field.expression
        parameters.extend((entity, field.key))
        value_column = _dimension_value_column(field.value_type)
        return (
            f"(SELECT d.{_ident(value_column)} FROM entity_dimensions d "
            "WHERE d.entity_type=%s AND d.field_key=%s "
            f"AND d.entity_id=e.{_ident(identity)})"
        )

    @staticmethod
    def _field(
        catalog: Mapping[str, FieldSpec],
        key: str,
        *,
        filterable: bool = False,
        sortable: bool = False,
    ) -> FieldSpec:
        field = catalog.get(key)
        if field is None:
            raise QueryContractError(f"Unknown field: {key}")
        if filterable and not field.filterable:
            raise QueryContractError(f"Field is not filterable: {key}")
        if sortable and not field.sortable:
            raise QueryContractError(f"Field is not sortable: {key}")
        return field

    @staticmethod
    def _access_clause(
        entity: str, access: AccessGrant, parameters: list[object]
    ) -> list[str]:
        if access.all_access and access.customer_ids is None and not access.restrictions:
            return []
        if entity == "customers":
            customer_scope, values = _customer_scope(access, alias="e")
            parameters.extend(values)
            return [customer_scope]
        customer_scope, values = _customer_scope(access, alias="c")
        parameters.extend(values)
        return [
            "EXISTS (SELECT 1 FROM customers c "
            f"WHERE c.record_id=e.record_id AND {customer_scope})"
        ]


def page_from_rows(
    request: QueryRequest,
    compiled: CompiledQuery,
    rows: Sequence[Mapping[str, object]],
) -> QueryPage:
    has_more = len(rows) > compiled.page_size
    visible = tuple(dict(row) for row in rows[: compiled.page_size])
    next_cursor = (
        encode_cursor(request, compiled.offset + len(visible), reference=compiled.reference_month) if has_more else None
    )
    return QueryPage(visible, has_more, next_cursor, compiled.snapshot)


def encode_cursor(request: QueryRequest, offset: int, *, reference: str | None = None) -> str:
    payload = {"v": 1, "offset": offset, "query": _query_fingerprint(request)}
    if reference:
        payload["reference_month"] = reference
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode("ascii")


def cursor_offset(request: QueryRequest) -> int:
    if not request.cursor:
        return 0
    try:
        payload = _cursor_payload(request.cursor)
        if (
            payload.get("v") != 1
            or payload.get("query") != _query_fingerprint(request)
            or not isinstance(payload.get("offset"), int)
            or payload["offset"] < 0
        ):
            raise ValueError
        return int(payload["offset"])
    except (ValueError, TypeError, json.JSONDecodeError) as error:
        raise QueryContractError(
            "cursor is invalid or belongs to a different query"
        ) from error


def _cursor_payload(cursor):
    return json.loads(base64.urlsafe_b64decode(cursor + "=" * (-len(cursor) % 4)))


def _query_fingerprint(request: QueryRequest) -> str:
    payload = request.model_dump(mode="json", exclude={"cursor"})
    if payload.get("snapshot_id") is None:
        payload.pop("snapshot_id", None)  # Preserve existing current-query cursors.
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(raw).hexdigest()


def _customer_scope(
    access: AccessGrant, *, alias: str
) -> tuple[str, list[object]]:
    clauses: list[str] = []
    values: list[object] = []
    if access.agent_names:
        placeholders = ",".join("%s" for _ in access.agent_names)
        clauses.append(
            f"({alias}.primary_owner IN ({placeholders}) "
            f"OR {alias}.secondary_owner IN ({placeholders}))"
        )
        values.extend(access.agent_names)
        values.extend(access.agent_names)
    if access.team_names:
        placeholders = ",".join("%s" for _ in access.team_names)
        clauses.append(
            f"({alias}.primary_owner_team IN ({placeholders}) "
            f"OR {alias}.secondary_owner_team IN ({placeholders}))"
        )
        values.extend(access.team_names)
        values.extend(access.team_names)
    base = "TRUE" if access.all_access else ("(" + " OR ".join(clauses) + ")" if clauses else "FALSE")
    if access.all_access:
        values = []
    if access.customer_ids is not None:
        if access.customer_ids:
            base += f" AND {alias}.record_id IN ({','.join('%s' for _ in access.customer_ids)})"
            values.extend(access.customer_ids)
        else:
            base += " AND FALSE"
    for restriction in access.restrictions:
        sql, params = _customer_scope(restriction, alias=alias)
        base += " AND (" + sql + ")"
        values.extend(params)
    return "(" + base + ")", values


def _comparison(
    field: FieldSpec,
    operator: str,
    value: Any,
    *,
    expression: str,
) -> tuple[str, list[object]]:
    if operator == "contains":
        if field.value_type == "text":
            return f"LOWER({expression}) LIKE LOWER(%s)", [f"%{str(value)}%"]
        if field.value_type == "json":
            return f"JSON_CONTAINS({expression}, CAST(%s AS JSON))", [
                json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            ]
        raise QueryContractError("contains is supported only for text and json fields")
    if operator == "in":
        values = [_coerce(field.value_type, item) for item in value]
        placeholders = ",".join("%s" for _ in values)
        return f"{expression} IN ({placeholders})", values
    symbol = {
        "eq": "=",
        "ne": "<>",
        "lt": "<",
        "lte": "<=",
        "gt": ">",
        "gte": ">=",
    }.get(operator)
    if symbol is None:
        raise QueryContractError(f"Unsupported filter operator: {operator}")
    return f"{expression} {symbol} %s", [_coerce(field.value_type, value)]


def _coerce(value_type: str, value: Any) -> object:
    try:
        if value_type == "number":
            return float(value)
        if value_type == "boolean":
            if isinstance(value, bool):
                return value
            if str(value).casefold() in {"true", "1", "yes"}:
                return True
            if str(value).casefold() in {"false", "0", "no"}:
                return False
            raise ValueError
        if value_type == "date":
            return value if isinstance(value, date) else date.fromisoformat(str(value))
        if value_type == "timestamp":
            return (
                value
                if isinstance(value, datetime)
                else datetime.fromisoformat(str(value).replace("Z", "+00:00"))
            )
        if value_type == "json":
            return json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        return str(value)
    except (TypeError, ValueError) as error:
        raise QueryContractError(f"Invalid {value_type} value for field") from error


def _dimension_value_column(value_type: str) -> str:
    return {
        "text": "value_text",
        "number": "value_number",
        "boolean": "value_boolean",
        "date": "value_date",
        "timestamp": "value_timestamp",
        "json": "value_json",
    }[value_type]


def _default_fields(entity: str) -> tuple[str, ...]:
    return {
        "customers": ("record_id", "display_name", "primary_owner", "secondary_owner"),
        "calls": (
            "call_id",
            "record_id",
            "occurred_at",
            "agent_name",
            "duration_seconds",
            "transcript_available",
        ),
        "events": (
            "event_id",
            "record_id",
            "event_type",
            "occurred_value",
            "occurred_precision",
            "occurred_sort_at",
        ),
    }[entity]


def _metric_alias(metric: MetricSpec, index: int) -> str:
    if metric.function == "count" and not metric.field:
        return "count"
    value = f"{metric.function}_{metric.field or index}"
    if len(value) <= 63:
        return value
    suffix = hashlib.sha256(value.encode()).hexdigest()[:8]
    return f"{value[:54]}_{suffix}"


def _ident(value: str) -> str:
    if not re.fullmatch(r"[a-z][a-z0-9_]{0,62}", value):
        raise QueryContractError(f"Unsafe SQL identifier: {value}")
    return f"`{value}`"

"""Shared MySQL connection configuration and lossless statement transport."""
from __future__ import annotations

import json
from datetime import datetime, timezone
from typing import Iterator, Sequence
from urllib.parse import parse_qs, unquote, urlparse

_EXECUTEMANY_TARGET_BYTES = 8 * 1024 * 1024

def mysql_connection_options(database_url: str) -> dict[str, object]:
    parsed = urlparse(database_url)
    if parsed.scheme not in {"mysql", "mysql+mysqlconnector"}:
        raise ValueError("CUSTOMER360_DATABASE_URL must use mysql://")
    if not parsed.hostname or not parsed.path.strip("/"):
        raise ValueError("CUSTOMER360_DATABASE_URL must include a host and database name")
    options: dict[str, object] = {
        "host": parsed.hostname,
        "port": parsed.port or 3306,
        "user": unquote(parsed.username or ""),
        "password": unquote(parsed.password or ""),
        "database": unquote(parsed.path.strip("/")),
        "charset": "utf8mb4",
        "collation": "utf8mb4_0900_bin",
        "use_unicode": True,
        "time_zone": "+00:00",
    }
    query = parse_qs(parsed.query, keep_blank_values=False)
    for key in ("unix_socket", "ssl_ca", "ssl_cert", "ssl_key"):
        if query.get(key):
            options[key] = query[key][-1]
    for key in ("ssl_disabled", "ssl_verify_cert", "ssl_verify_identity"):
        if query.get(key):
            options[key] = _boolean(query[key][-1])
    return options


def _split_sql_script(script: str) -> list[str]:
    statements: list[str] = []
    current: list[str] = []
    quote: str | None = None
    escaped = False
    for character in script:
        if escaped:
            current.append(character)
            escaped = False
            continue
        if character == "\\" and quote is not None:
            current.append(character)
            escaped = True
            continue
        if character in {"'", '"', "`"}:
            current.append(character)
            if quote is None:
                quote = character
            elif quote == character:
                quote = None
            continue
        if character == ";" and quote is None:
            statement = "".join(current).strip()
            if statement:
                statements.append(statement)
            current = []
            continue
        current.append(character)
    trailing = "".join(current).strip()
    if trailing:
        statements.append(trailing)
    return statements


def _db_value(value: object) -> object:
    if isinstance(value, datetime) and value.tzinfo is not None:
        return value.astimezone(timezone.utc).replace(tzinfo=None)
    if isinstance(value, (dict, list, tuple)):
        return json.dumps(value, ensure_ascii=False, separators=(",", ":"), default=str)
    return value


def _executemany_batches(
    values: Sequence[Sequence[object]],
    *,
    target_bytes: int = _EXECUTEMANY_TARGET_BYTES,
) -> Iterator[list[tuple[object, ...]]]:
    """Keep transport packets bounded without dropping or shortening any value."""
    batch: list[tuple[object, ...]] = []
    batch_bytes = 0
    for raw_row in values:
        row = tuple(_db_value(value) for value in raw_row)
        row_bytes = sum(_parameter_size(value) for value in row) + len(row) * 8
        if batch and batch_bytes + row_bytes > target_bytes:
            yield batch
            batch = []
            batch_bytes = 0
        batch.append(row)
        batch_bytes += row_bytes
    if batch:
        yield batch


def _parameter_size(value: object) -> int:
    if value is None:
        return 4
    if isinstance(value, bytes):
        return len(value)
    if isinstance(value, str):
        return len(value.encode("utf-8"))
    return len(str(value).encode("utf-8"))


def _boolean(value: str) -> bool:
    normalized = value.strip().casefold()
    if normalized in {"1", "true", "yes", "on"}:
        return True
    if normalized in {"0", "false", "no", "off"}:
        return False
    raise ValueError(f"Invalid boolean query option: {value!r}")

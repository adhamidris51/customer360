from __future__ import annotations

import hashlib
import json
from contextlib import contextmanager
from datetime import datetime, timezone
from decimal import Decimal
from typing import Iterator, Mapping, Sequence

import mysql.connector
from mysql.connector.pooling import MySQLConnectionPool

from customer360.mysql_transport import mysql_connection_options, _split_sql_script, _db_value, _executemany_batches


_JSON_COLUMNS = {
    "source_patch",
    "dimension_freshness",
    "analysis_payload",
    "definition",
    "origin",
    "result",
    "metrics",
    "arguments",
    "counters",
    "data_payload",
    "details",
    "payload",
    "permissions",
    "response_payload",
    "scope_snapshot",
    "scopes",
    "transcript_payload",
    "value_json",
}


class CursorResult:
    def __init__(self, cursor) -> None:
        self._cursor = cursor

    @property
    def rowcount(self) -> int:
        return int(self._cursor.rowcount)

    @property
    def lastrowid(self) -> int | None:
        value = self._cursor.lastrowid
        return int(value) if value is not None else None

    def fetchone(self, *, json_columns: Sequence[str] | None = None) -> dict[str, object] | None:
        try:
            row = self._cursor.fetchone()
            return _normalize_row(row, json_columns=json_columns) if row is not None else None
        finally:
            self._cursor.close()

    def fetchall(self, *, json_columns: Sequence[str] | None = None) -> list[dict[str, object]]:
        try:
            return [_normalize_row(row, json_columns=json_columns)
                    for row in self._cursor.fetchall()]
        finally:
            self._cursor.close()


class StreamingCursorResult:
    """Unbuffered cursor that keeps row types consistent with normal queries."""

    def __init__(self, cursor) -> None:
        self._cursor = cursor

    def execute(
        self, statement: str, parameters: Sequence[object] | None = None
    ) -> None:
        self._cursor.execute(
            statement, tuple(_db_value(value) for value in parameters or ())
        )

    def fetchmany(self, size: int, *, json_columns: Sequence[str] | None = None) -> list[dict[str, object]]:
        return [_normalize_row(row, json_columns=json_columns) for row in self._cursor.fetchmany(size)]

    def close(self) -> None:
        self._cursor.close()


class MysqlConnection:
    def __init__(self, connection) -> None:
        self._connection = connection

    @property
    def connection_id(self) -> int:
        return int(self._connection.connection_id)

    def execute(
        self, statement: str, parameters: Sequence[object] | None = None
    ) -> CursorResult:
        # Buffer result sets so a caller can safely use ``fetchone`` and return
        # the pooled connection without leaving unread rows behind.
        cursor = self._connection.cursor(dictionary=True, buffered=True)
        cursor.execute(statement, tuple(_db_value(value) for value in parameters or ()))
        return CursorResult(cursor)

    def executemany(
        self, statement: str, values: Sequence[Sequence[object]]
    ) -> None:
        cursor = self._connection.cursor()
        try:
            for batch in _executemany_batches(values):
                cursor.executemany(statement, batch)
        finally:
            cursor.close()

    @contextmanager
    def cursor(self):
        cursor = self._connection.cursor(dictionary=True, buffered=True)
        try:
            yield cursor
        finally:
            cursor.close()

    @contextmanager
    def streaming_cursor(self):
        cursor = self._connection.cursor(dictionary=True, buffered=False)
        try:
            yield StreamingCursorResult(cursor)
        finally:
            cursor.close()

    def commit(self) -> None:
        self._connection.commit()

    def rollback(self) -> None:
        self._connection.rollback()


class MysqlPool:
    def __init__(self, database_url: str, *, max_size: int, name: str) -> None:
        self.database_url = database_url
        self.max_size = max_size
        digest = hashlib.sha256(f"{name}\0{database_url}".encode()).hexdigest()[:12]
        self.pool_name = f"customer360_{digest}"
        self._pool: MySQLConnectionPool | None = None

    def open(self, *, wait: bool = True, timeout: int = 30) -> None:
        del wait, timeout
        if self._pool is None:
            self._pool = MySQLConnectionPool(
                pool_name=self.pool_name,
                pool_size=self.max_size,
                pool_reset_session=True,
                **mysql_connection_options(self.database_url),
            )

    def close(self) -> None:
        # mysql-connector returns connections to the pool when each request ends.
        # The pool has no public close operation and is discarded with the worker.
        self._pool = None

    @contextmanager
    def dedicated_read(self) -> Iterator[MysqlConnection]:
        # Reserve existing pool capacity, but never recycle a connection whose
        # statement may be cancelled from another API process. Otherwise a
        # delayed KILL could hit the next unrelated borrower of that connection.
        with self.connection():
            with mysql_connection(self.database_url) as connection:
                yield connection

    @contextmanager
    def connection(self) -> Iterator[MysqlConnection]:
        if self._pool is None:
            raise RuntimeError("The MySQL connection pool is not open.")
        raw = self._pool.get_connection()
        connection = MysqlConnection(raw)
        try:
            yield connection
            raw.commit()
        except Exception:
            raw.rollback()
            raise
        finally:
            raw.close()


@contextmanager
def mysql_connection(database_url: str, *, autocommit: bool = False):
    raw = mysql.connector.connect(**mysql_connection_options(database_url))
    raw.autocommit = autocommit
    connection = MysqlConnection(raw)
    try:
        yield connection
        if not autocommit:
            raw.commit()
    except Exception:
        if not autocommit:
            raw.rollback()
        raise
    finally:
        raw.close()


def execute_script(connection: MysqlConnection, script: str) -> None:
    for statement in _split_sql_script(script):
        connection.execute(statement)


def _normalize_row(row: Mapping[str, object], *,
                   json_columns: Sequence[str] | None = None) -> dict[str, object]:
    json_fields = _JSON_COLUMNS if json_columns is None else json_columns
    result: dict[str, object] = {}
    for key, value in row.items():
        if key in json_fields and isinstance(value, (str, bytes, bytearray)):
            try:
                value = json.loads(value)
            except (json.JSONDecodeError, UnicodeDecodeError):
                pass
        if isinstance(value, datetime) and value.tzinfo is None:
            value = value.replace(tzinfo=timezone.utc)
        if isinstance(value, Decimal) and value == value.to_integral_value():
            value = int(value)
        result[str(key)] = value
    return result

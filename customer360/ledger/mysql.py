"""MySQL connections for durable ingestion state, separate from serving tables."""
from __future__ import annotations

from contextlib import contextmanager, suppress
from typing import Iterator

import mysql.connector

from customer360.mysql_transport import mysql_connection_options, _executemany_batches
from .sql import mysql_parameters


class Row:
    """Named and positional access used by ingestion readers."""

    def __init__(self, columns, values):
        self.columns = tuple(columns)
        self.values = tuple(values)

    def keys(self):
        return self.columns

    def __getitem__(self, key):
        return self.values[key if isinstance(key, (int, slice)) else self.columns.index(key)]

    def __iter__(self):
        return iter(self.values)

    def __len__(self):
        return len(self.values)


class Result:
    def __init__(self, cursor):
        self.cursor = cursor
        self.columns = tuple(cursor.column_names) if cursor.with_rows else ()
        self.rowcount = cursor.rowcount
        self.lastrowid = cursor.lastrowid
        if not cursor.with_rows:
            cursor.close()

    def fetchone(self):
        value = self.cursor.fetchone()
        # All singleton callers intentionally consume one result. Drain before
        # closing so an unbuffered connection is reusable after a LIMIT query.
        while self.cursor.fetchmany(1000):
            pass
        self.cursor.close()
        return Row(self.columns, value) if value is not None else None

    def fetchall(self):
        try:
            rows = [Row(self.columns, value) for value in self.cursor.fetchall()]
        except BaseException:
            with suppress(Exception):
                self.cursor.close()
            raise
        self.cursor.close()
        return rows

    def fetchmany(self, size=1000):
        values = self.cursor.fetchmany(size)
        if not values:
            self.cursor.close()
        return [Row(self.columns, value) for value in values]

    def __iter__(self):
        try:
            for value in self.cursor:
                yield Row(self.columns, value)
        except BaseException:
            with suppress(Exception):
                self.cursor.close()
            raise
        else:
            self.cursor.close()


class Connection:
    dialect = "mysql"

    def __init__(self, url: str, *, streaming: bool = False):
        self.raw = mysql.connector.connect(**mysql_connection_options(url))
        self.streaming = streaming
        self.changed = False
        cursor = self.raw.cursor()
        cursor.execute("SET SESSION sql_mode=CONCAT(@@sql_mode, ',ANSI_QUOTES,STRICT_ALL_TABLES,NO_AUTO_VALUE_ON_ZERO')")
        cursor.close()

    @property
    def in_transaction(self):
        return self.raw.in_transaction

    def execute(self, statement, parameters=()):
        native = getattr(statement, "mysql", statement)
        if native.lstrip().split(None, 1)[0].upper() in {"INSERT", "UPDATE", "DELETE", "REPLACE"}:
            self.changed = True
        cursor = self.raw.cursor(buffered=not self.streaming)
        try:
            cursor.execute(mysql_parameters(native), tuple(parameters))
        except BaseException:
            # An interrupted unbuffered query can leave unread results. Preserve
            # the interruption; the owning connection will close its socket.
            with suppress(Exception):
                cursor.close()
            raise
        return Result(cursor)

    def executemany(self, statement, parameters):
        self.changed = True
        cursor = self.raw.cursor(buffered=True)
        try:
            for batch in _executemany_batches(parameters):
                cursor.executemany(mysql_parameters(getattr(statement, "mysql", statement)), batch)
            return Result(cursor)
        except BaseException:
            # An interrupted unbuffered query can leave unread results. Preserve
            # the interruption; the owning connection will close its socket.
            with suppress(Exception):
                cursor.close()
            raise

    def commit(self):
        self.raw.commit()

    def rollback(self):
        self.raw.rollback()

    def close(self):
        self.raw.close()


@contextmanager
def connection(url: str, *, streaming: bool = False) -> Iterator[Connection]:
    value = Connection(url, streaming=streaming)
    try:
        yield value
        value.commit()
    except BaseException:
        value.rollback()
        raise
    finally:
        value.close()



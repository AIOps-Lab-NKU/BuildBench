"""Small SQLite/PostgreSQL compatibility layer for BuildBench stores."""

from __future__ import annotations

import os
import sqlite3
import threading
from pathlib import Path
from typing import Any, Iterable, Iterator, Mapping, Sequence


class DatabaseIntegrityError(RuntimeError):
    """Normalized integrity error raised by either database backend."""


class DatabaseUnavailable(RuntimeError):
    pass


class ClosingSQLiteConnection(sqlite3.Connection):
    """Commit or roll back a context, then release the Windows file handle."""

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        try:
            super().__exit__(exc_type, exc, traceback)
        finally:
            self.close()


class DatabaseRow(dict[str, object]):
    """Mapping row that retains sqlite-style numeric column access."""

    def __getitem__(self, key: str | int) -> object:
        if isinstance(key, int):
            return tuple(self.values())[key]
        return super().__getitem__(key)


class PostgresCursor:
    def __init__(self, cursor: Any, *, lastrowid: int | None = None):
        self._cursor = cursor
        self.lastrowid = lastrowid

    @property
    def rowcount(self) -> int:
        return int(self._cursor.rowcount)

    @staticmethod
    def _row(value: Mapping[str, object] | None) -> DatabaseRow | None:
        return DatabaseRow(value) if value is not None else None

    def fetchone(self) -> DatabaseRow | None:
        return self._row(self._cursor.fetchone())

    def fetchall(self) -> list[DatabaseRow]:
        return [DatabaseRow(row) for row in self._cursor.fetchall()]

    def __iter__(self) -> Iterator[DatabaseRow]:
        for row in self._cursor:
            yield DatabaseRow(row)


class PostgresConnection:
    def __init__(self, raw: Any, pool: Any):
        self._raw = raw
        self._pool = pool
        self._closed = False

    @staticmethod
    def _sql(sql: str) -> tuple[str, str | None]:
        stripped = sql.strip()
        if stripped == "BEGIN IMMEDIATE":
            return "BEGIN", None
        transformed = sql.replace("?", "%s")
        returning: str | None = None
        upper = transformed.upper()
        if upper.lstrip().startswith("INSERT INTO EVALUATION_EVENTS"):
            transformed = transformed.rstrip().rstrip(";") + " RETURNING event_id"
            returning = "event_id"
        elif upper.lstrip().startswith("INSERT INTO EVALUATION_AUDIT_EVENTS"):
            transformed = transformed.rstrip().rstrip(";") + " RETURNING audit_id"
            returning = "audit_id"
        if (
            "FROM evaluation_case_runs AS cr" in transformed
            and "LIMIT 1" in transformed
            and "FOR UPDATE" not in transformed
        ):
            transformed = (
                transformed.rstrip().rstrip(";")
                + " FOR UPDATE OF cr SKIP LOCKED"
            )
        if (
            "FROM development_validation_cases AS c" in transformed
            and "LIMIT 1" in transformed
            and "FOR UPDATE" not in transformed
        ):
            transformed = (
                transformed.rstrip().rstrip(";")
                + " FOR UPDATE OF c SKIP LOCKED"
            )
        return transformed, returning

    def execute(
        self,
        sql: str,
        parameters: Sequence[object] | None = None,
    ) -> PostgresCursor:
        transformed, returning = self._sql(sql)
        try:
            cursor = self._raw.execute(transformed, tuple(parameters or ()))
        except Exception as error:
            sqlstate = str(getattr(error, "sqlstate", "") or "")
            if sqlstate.startswith("23"):
                raise DatabaseIntegrityError(str(error)) from error
            raise
        lastrowid = None
        if returning:
            row = cursor.fetchone()
            if row is not None:
                lastrowid = int(row[returning])
        return PostgresCursor(cursor, lastrowid=lastrowid)

    def executescript(self, sql: str) -> None:
        self._raw.execute(sql, prepare=False)

    def close(self) -> None:
        if not self._closed:
            self._pool.putconn(self._raw)
            self._closed = True

    def __enter__(self) -> "PostgresConnection":
        return self

    def __exit__(self, exc_type: object, exc: object, traceback: object) -> None:
        if exc is not None:
            try:
                self._raw.rollback()
            except Exception:
                pass
        self.close()


_POOLS: dict[str, Any] = {}
_POOL_LOCK = threading.Lock()


def _postgres_pool(database_url: str) -> Any:
    with _POOL_LOCK:
        if database_url in _POOLS:
            return _POOLS[database_url]
        try:
            from psycopg.rows import dict_row
            from psycopg_pool import ConnectionPool
        except ImportError as error:
            raise DatabaseUnavailable(
                "PostgreSQL support requires psycopg[binary,pool]."
            ) from error
        pool = ConnectionPool(
            conninfo=database_url,
            min_size=1,
            max_size=int(os.environ.get("BB_DATABASE_POOL_MAX", "10")),
            kwargs={"autocommit": True, "row_factory": dict_row},
            open=True,
        )
        _POOLS[database_url] = pool
        return pool


class RelationalDatabase:
    def __init__(self, target: Path | str):
        raw = str(target)
        self.is_postgres = raw.startswith(("postgresql://", "postgres://"))
        self.database_url = raw if self.is_postgres else None
        self.database_path = None if self.is_postgres else Path(target).resolve()
        if self.database_path is not None:
            self.database_path.parent.mkdir(parents=True, exist_ok=True)

    def same_target(self, other: RelationalDatabase | None) -> bool:
        if not isinstance(other, RelationalDatabase) or self.is_postgres != other.is_postgres:
            return False
        if self.is_postgres:
            return self.database_url == other.database_url
        return self.database_path == other.database_path

    def connect(self) -> sqlite3.Connection | PostgresConnection:
        if not self.is_postgres:
            connection = sqlite3.connect(
                self.database_path,
                timeout=30,
                isolation_level=None,
                factory=ClosingSQLiteConnection,
            )
            connection.row_factory = sqlite3.Row
            connection.execute("PRAGMA foreign_keys = ON")
            connection.execute("PRAGMA busy_timeout = 30000")
            return connection
        pool = _postgres_pool(str(self.database_url))
        try:
            raw = pool.getconn(timeout=10)
        except Exception as error:
            raise DatabaseUnavailable("PostgreSQL is unavailable.") from error
        return PostgresConnection(raw, pool)

    def health(self) -> bool:
        try:
            with self.connect() as connection:
                connection.execute("SELECT 1").fetchone()
            return True
        except Exception:
            return False


def configured_database_target(fallback: Path) -> Path | str:
    return os.environ.get("BB_DATABASE_URL") or fallback

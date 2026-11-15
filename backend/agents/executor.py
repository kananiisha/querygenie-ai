"""
Query Executor: runs a validated SQL query against the database
and returns results as a list of dicts.

Defense in depth: the Validator already rejects anything but a single SELECT,
and this module independently opens SQLite connections in read-only mode
(PRAGMA query_only), so a write statement would be refused by the database
itself even if one slipped through. On a public deployment it also caps the
result size and the run time of a query.
"""

import os
import re
import time
from dotenv import load_dotenv
from sqlalchemy import create_engine, event, text
from sqlalchemy.pool import NullPool

load_dotenv()

# Use the same DB as the main app
DATABASE_URL = os.environ.get("DATABASE_URL", "sqlite:///./querygenie_dev.db")

_engines: dict = {}


def _is_production() -> bool:
    return bool(os.environ.get("RENDER")) or os.environ.get("ENV", "").lower() == "production"


def _limit(name: str, production_default: int) -> int:
    """Integer limit from the environment. Defaults apply only on a deployment; 0 means no limit."""
    default = production_default if _is_production() else 0
    try:
        return int(os.environ.get(name, default))
    except ValueError:
        return default


def normalize_sqlite_sql(sql: str) -> str:
    """Convert PostgreSQL cast syntax into SQLite-compatible CAST(...) calls."""
    if not sql:
        return ""
    normalized = sql.strip()
    normalized = re.sub(
        r"(?P<expr>NULL|TRUE|FALSE|CURRENT_DATE|CURRENT_TIMESTAMP|[A-Za-z_][A-Za-z0-9_\"\.]*(?:\.[A-Za-z_][A-Za-z0-9_\"\.]*)*|\([^)]*\)|'[^']*')::(?P<type>[A-Za-z_]+(?:\s*\([^)]*\))?)",
        lambda m: f"CAST({m.group('expr')} AS {m.group('type')})",
        normalized,
        flags=re.IGNORECASE,
    )
    return normalized


def _get_engine(url: str):
    """One engine per database URL (the old code built a new engine on every query)."""
    engine = _engines.get(url)
    if engine is not None:
        return engine

    if url.startswith("sqlite"):
        # NullPool: connections close as soon as they are released, so the database file is not kept locked.
        engine = create_engine(url, poolclass=NullPool)

        @event.listens_for(engine, "connect")
        def _on_connect(dbapi_conn, record):
            cursor = dbapi_conn.cursor()
            cursor.execute("PRAGMA query_only = ON")  # the database itself refuses writes
            cursor.close()

            def _abort_if_past_deadline():
                deadline = record.info.get("deadline")
                return 1 if deadline and time.time() > deadline else 0  # non-zero aborts the query

            dbapi_conn.set_progress_handler(_abort_if_past_deadline, 10000)
    else:
        # For PostgreSQL, connect with a database role that only has SELECT permission.
        engine = create_engine(url)

    _engines[url] = engine
    return engine


def execute_query(sql: str) -> list[dict]:
    """
    Executes a SELECT query and returns results as a list of dicts.
    Raises an exception if the query fails.
    """
    safe_sql = normalize_sqlite_sql(sql)
    engine = _get_engine(DATABASE_URL)

    max_rows = _limit("MAX_RESULT_ROWS", 1000)
    timeout = _limit("QUERY_TIMEOUT_SECONDS", 10)

    with engine.connect() as conn:
        conn.connection.info["deadline"] = (time.time() + timeout) if timeout > 0 else None
        result = conn.execute(text(safe_sql))
        columns = list(result.keys())

        if max_rows > 0:
            rows = result.fetchmany(max_rows + 1)
            if len(rows) > max_rows:
                raise ValueError(f"The result is larger than {max_rows} rows, which the public demo does not allow.")
        else:
            rows = result.fetchall()

        return [dict(zip(columns, row)) for row in rows]


if __name__ == "__main__":
    test_sql = "SELECT name, city FROM customers WHERE city = 'Mumbai'"
    results = execute_query(test_sql)
    print(f"Results: {results}")
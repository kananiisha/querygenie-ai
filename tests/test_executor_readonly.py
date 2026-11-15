"""
Tests that the executor's database connection is read-only and that the
public-demo limits (row cap, query timeout) work. Uses a temporary SQLite file.
"""

import sqlite3

import pytest

from backend.agents import executor


@pytest.fixture()
def db(tmp_path, monkeypatch):
    path = tmp_path / "t.db"
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE items (id INTEGER, name TEXT)")
    conn.executemany("INSERT INTO items VALUES (?, ?)", [(i, f"item{i}") for i in range(1, 21)])
    conn.commit()
    conn.close()
    monkeypatch.setattr(executor, "DATABASE_URL", f"sqlite:///{path.as_posix()}")
    for var in ("RENDER", "ENV", "MAX_RESULT_ROWS", "QUERY_TIMEOUT_SECONDS"):
        monkeypatch.delenv(var, raising=False)
    return path


def _row_count(path):
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT COUNT(*) FROM items").fetchone()[0]
    finally:
        conn.close()


def test_select_works(db):
    rows = executor.execute_query("SELECT id, name FROM items WHERE id <= 2 ORDER BY id")
    assert rows == [{"id": 1, "name": "item1"}, {"id": 2, "name": "item2"}]


@pytest.mark.parametrize("sql", [
    "DELETE FROM items",
    "INSERT INTO items VALUES (99, 'x')",
    "UPDATE items SET name = 'x'",
    "DROP TABLE items",
    "CREATE TABLE evil (a INTEGER)",
    "ALTER TABLE items ADD COLUMN extra TEXT",
])
def test_writes_are_refused_by_the_database_itself(db, sql):
    with pytest.raises(Exception):
        executor.execute_query(sql)
    assert _row_count(db) == 20  # data untouched


def test_row_cap_applies_only_when_deployed(db, monkeypatch):
    assert len(executor.execute_query("SELECT * FROM items")) == 20  # local: no cap
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("MAX_RESULT_ROWS", "5")
    with pytest.raises(ValueError):
        executor.execute_query("SELECT * FROM items")
    assert len(executor.execute_query("SELECT * FROM items LIMIT 5")) == 5  # exactly at the cap is fine


def test_runaway_query_is_stopped_on_a_deployment(db, monkeypatch):
    monkeypatch.setenv("RENDER", "true")
    monkeypatch.setenv("QUERY_TIMEOUT_SECONDS", "1")
    runaway = (
        "WITH RECURSIVE c(x) AS (SELECT 1 UNION ALL SELECT x + 1 FROM c WHERE x < 1000000000) "
        "SELECT COUNT(*) FROM c"
    )
    with pytest.raises(Exception):
        executor.execute_query(runaway)
    # the connection still works afterwards
    assert executor.execute_query("SELECT COUNT(*) AS n FROM items")[0]["n"] == 20


def test_switching_database_url_uses_a_different_engine(db, tmp_path, monkeypatch):
    other = tmp_path / "other.db"
    conn = sqlite3.connect(other)
    conn.execute("CREATE TABLE items (id INTEGER, name TEXT)")
    conn.execute("INSERT INTO items VALUES (1, 'only')")
    conn.commit()
    conn.close()
    monkeypatch.setattr(executor, "DATABASE_URL", f"sqlite:///{other.as_posix()}")
    assert executor.execute_query("SELECT COUNT(*) AS n FROM items")[0]["n"] == 1

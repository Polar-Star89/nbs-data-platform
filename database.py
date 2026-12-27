"""
Save the clean rows into a SQLite database
"""
import sqlite3

from catalog import get_tables
from clean import clean_table
from config import DATA
from storage import is_done, load


def create_tables(conn):
    """
    Create two tables if they do not exist
    """
    conn.execute("""
        CREATE TABLE IF NOT EXISTS indicators (
            indicator_id TEXT PRIMARY KEY,
            name         TEXT,
            unit         TEXT
        )
    """)
    conn.execute("""
        CREATE TABLE IF NOT EXISTS data_values (
            indicator_id TEXT REFERENCES indicators (indicator_id),
            area         TEXT,
            period       TEXT,
            value        REAL,
            PRIMARY KEY (indicator_id, area, period)
        )
    """)


def save_rows(conn, rows):
    """
    Save rows. If a row already exists, replace it.
    """
    for row in rows:
        conn.execute(
            "INSERT OR REPLACE INTO indicators VALUES (?, ?, ?)",
            (row["indicator_id"], row["name"], row["unit"]))
        conn.execute(
            "INSERT OR REPLACE INTO data_values VALUES (?, ?, ?, ?)",
            (row["indicator_id"], row["area"], row["period"], row["value"]))


if __name__ == "__main__":
    conn = sqlite3.connect(DATA / "nbs.db")
    create_tables(conn)
    for table in get_tables():
        if is_done(table):
            save_rows(conn, clean_table(load(table)))
    conn.commit()
    print("indicators: ", conn.execute("SELECT * FROM indicators").fetchone())
    print("data_values:", conn.execute("SELECT * FROM data_values").fetchone())
    conn.close()
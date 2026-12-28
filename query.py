"""
Example: show the values of one period
"""
import sqlite3

from config import DATABASES, DB_FILE
from database import WrongDatabase, check_structure

# 标准期间和频率要一起给，年、季、月才不会混。例如 "2025Q3" 和 "quarter"，"2025-11" 和 "month"
PERIOD, FREQUENCY = "2025", "year"


def get_rows(conn, period, frequency):
    """
    Return (database, table, indicator, area, period, frequency, source code,
            value, unit, standard unit, status, updated_at)
    """
    rows = conn.execute("""
        SELECT d.source, t.path, d.name, COALESCE(a.name, d.area), d.period_std, d.frequency, d.period,
               d.value, d.unit, COALESCE(d.unit_std, 'to check'), d.status, d.updated_at
        FROM data_values d
        JOIN source_tables t ON d.source = t.source AND d.table_id = t.table_id
        LEFT JOIN areas a ON d.area = a.area
        WHERE d.period_std = ? AND d.frequency = ?
        ORDER BY d.source, t.path, d.name, d.area
    """, (period, frequency))
    # 来源库编号换成名称
    return [(DATABASES[r[0]][0], *r[1:]) for r in rows]


if __name__ == "__main__":
    if not DB_FILE.exists():
        raise SystemExit("No database yet. Run python database.py first.")
    # 只读打开，查询不会改动数据库
    conn = sqlite3.connect(f"{DB_FILE.as_uri()}?mode=ro", uri=True)
    try:
        check_structure(conn, complete=True)
    except (WrongDatabase, sqlite3.DatabaseError) as e:
        conn.close()
        raise SystemExit(f"Stopped: {e}")
    # status 不是 valid 的值要先核对再用，含义见 database.py
    print("database | table | indicator | area | period | frequency | source code | value | unit | standard unit | status | updated_at")
    for row in get_rows(conn, PERIOD, FREQUENCY):
        print(*row, sep=" | ")
    conn.close()

import sqlite3
from config import DATA

conn = sqlite3.connect(DATA / "nbs.db")
rows = conn.execute("""
    SELECT i.name, d.period, d.value
    FROM data_values d
    JOIN indicators i ON d.indicator_id = i.indicator_id
    WHERE d.period = '2025YY'
""").fetchall()

for row in rows:
    print(row)
conn.close()
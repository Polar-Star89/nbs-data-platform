"""
storage file
"""
import gzip
import json
from datetime import datetime

from config import DATA, DATABASES


def table_file(table):
    return DATA / "raw" / DATABASES[table["code"]][0] / f"{table['id']}.json.gz"


def is_done(table):
    """
    if file already exists
    """
    return table_file(table).exists()


def save(table, indicators, results):
    path = table_file(table)
    path.parent.mkdir(parents=True, exist_ok=True)
    doc = {
        "database": DATABASES[table["code"]][0],
        "table": table,
        "fetched_at": datetime.now().isoformat(timespec="seconds"),
        "indicators": indicators,
        "results": results,
    }
    temp = path.with_suffix(".tmp")
    with gzip.open(temp, "wt", encoding="utf-8") as f:
        json.dump(doc, f, ensure_ascii=False)
    temp.replace(path)


def load(table):
    """Read a table that has been saved"""
    with gzip.open(table_file(table), "rt", encoding="utf-8") as f:
        return json.load(f)


def save_catalog(code, tables):
    DATA.mkdir(exist_ok=True)
    text = json.dumps(tables, ensure_ascii=False, indent=1)
    (DATA / f"catalog_{code}.json").write_text(text, encoding="utf-8")


def load_catalog(code):
    path = DATA / f"catalog_{code}.json"
    if not path.exists():
        return None
    return json.loads(path.read_text(encoding="utf-8"))

"""
Clean the data: turn one saved table into simple rows
"""
from catalog import get_tables
from storage import is_done, load


def clean_table(doc):
    """
    One value becomes one row
    """
    rows = []
    for result in doc["results"]:
        for year in result:
            for v in year["values"]:
                if v["value"] in ("", None):
                    continue
                unit = v["du_name"].strip()
                name = v["i_showname"].strip()
                rows.append({
                    "indicator_id": v["_id"],          
                    "name": name,
                    "unit": unit,
                    "period": year["code"],
                    "area": v["da"],
                    "value": float(v["value"]),
                })
    return rows



if __name__ == "__main__":
    for table in get_tables():
        if is_done(table):
            rows = clean_table(load(table))
            print(len(rows), "rows", table["path"])

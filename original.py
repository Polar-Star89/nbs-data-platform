"""
Show a table as it is on the website, only from the saved files. Nothing is cleaned or changed.
python original.py 3:6331ad868e8b4f55b8e9b6e765609ce1           the version in use
python original.py 3:6331ad868e8b4f55b8e9b6e765609ce1 VERSION   another version, "old" is the old file
只用已保存的文件，按网站的样子显示一张表，不清洗、不改动。不写版本就显示正在用的版本，old 是旧文件。
"""
import sys

from config import DATABASES, PROVINCES
from fetcher import get_area, is_blank
from storage import check_doc, known_names, load_saved, saved_names

# 网站只给英文地区名，中文名来自 config.py，两个都显示 / the website only gives English names for provinces, show both
CHINESE = {x["value"]: x["text"] for x in PROVINCES}


def build_table(doc):
    """
    Turn a saved table into its three sides and the cells.
    The order is the same as in the responses. A cell is the original text of the value.
    cells: {(indicator id, area code, period code): original text}
    no_area: values where the website did not say the area, as (indicator id, period code, original text)
    把保存的表整理成指标、期间、地区三个方向和单元格，顺序和响应一样，单元格是原文。
    no_area 是网站没有写明地区的值。
    """
    indicators = [{
        "id": x["_id"], "name": x["i_showname"], "unit": x["du_name"], "order": x["ds_order"],
        # 指标由哪几部分组成。网站没有给明确的上下级，只有这些部分 / what an indicator is made of; the website gives no clear parent
        "parts": [x.get(k) for k in ("_name", "kj1_name", "kj2_name", "kj3_name", "dp_name")],
        "codes": x.get("ek"),
        "notes": [x.get("i_mark"), x.get("i_annotation")],
        "decimals": x.get("num_accuracy_value"),
        "source": x,        # 网站给的全部字段 / all fields from the website
    } for x in doc["indicators"]]
    periods, areas, cells, no_area = {}, {}, {}, []
    for batch in doc["results"]:
        for period in batch:
            periods.setdefault(period["code"], period.get("name"))
            for v in period["values"]:
                area = get_area(v)
                if area is None:
                    no_area.append((v["_id"], period["code"], v["value"]))
                    continue
                areas.setdefault(area, v.get("da_name") or v.get("area"))
                key = (v["_id"], area, period["code"])
                if key in cells:
                    raise ValueError(f"two values in one cell: {key}")
                cells[key] = v["value"]
    return {
        "database": doc["database"], "path": doc["table"]["path"], "explain": doc["table"].get("explain"),
        "fetched_at": doc["fetched_at"], "version": doc.get("version"),     # 旧文件没有版本 / old files have no version
        "indicators": indicators,
        "periods": [{"code": k, "name": x} for k, x in periods.items()],
        "areas": [{"code": k, "name": x, "chinese": CHINESE.get(k, x)} for k, x in areas.items()],
        "cells": cells, "no_area": no_area,
    }


def show(view, limit=5):
    """
    Print the header, the notes and the first periods that have any value
    显示表头、说明和最前面几个有内容的期间。
    """
    print(view["path"])
    print("fetched at", view["fetched_at"], "- version", view["version"] or "not known (old file)")
    print(f"{len(view['indicators'])} indicators, {len(view['periods'])} periods, {len(view['areas'])} areas")
    if view["explain"]:
        print("note:", view["explain"])
    area = view["areas"][0]
    filled = [p for p in view["periods"]
              if any(not is_blank(view["cells"].get((i["id"], area["code"], p["code"]))) for i in view["indicators"])][:limit]
    print("|", f"{area['chinese']} ({area['name']})", "|", *[f"{p['name']} |" for p in filled])
    for i in view["indicators"]:
        print("|", i["name"], "|", *[f"{view['cells'].get((i['id'], area['code'], p['code']))} |" for p in filled])


def load_shown(table, version=None):
    """
    Read the version that was asked for, or the one in use. If that one is damaged or gone, say so and take the next good one.
    读取指定的版本，没有指定就读正在用的。正在用的坏了或不见了，写明原因，再退回更早的好版本。
    """
    names, problem = [version] if version else known_names(table), None
    for name in names:
        try:
            doc = load_saved(table, name)
            check_doc(table, doc)
            return doc
        except Exception as e:      # 坏文件什么错都可能出 / a bad file can give any error
            problem = problem or f"{type(e).__name__}: {e}"
            if name != names[-1]:
                print(f"NOT the version in use, {name} cannot be read: {type(e).__name__}: {e}")
    raise ValueError(problem or "not saved")


def main(args):
    """
    Return 0, or stop with a message that says why
    正常返回 0，否则写明原因并退出。
    """
    if len(args) not in (1, 2) or ":" not in args[0]:
        raise SystemExit("Usage: python original.py DATABASE:TABLE [VERSION]")
    code, table_id = args[0].split(":", 1)
    if code not in DATABASES or not table_id:
        raise SystemExit(f"There is no database {code}, use one of: {', '.join(DATABASES)}")
    table = {"code": code, "id": table_id}
    try:
        doc = load_shown(table, *args[1:])
    except (OSError, ValueError, KeyError) as e:
        raise SystemExit(f"Cannot read this table: {e}. Saved versions: {', '.join(saved_names(table)) or 'none'}")
    show(build_table(doc))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))

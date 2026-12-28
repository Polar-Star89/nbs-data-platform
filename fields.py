"""
Which fields are in the saved responses of a table, and which are missing? No request is sent.
python fields.py 3:6331ad868e8b4f55b8e9b6e765609ce1 ...    these tables, without arguments all saved tables
"all": every record has it. "3 of 5": some have it. "none": the website left it empty, or it is not there. Nothing is guessed.
保存的响应里有哪些字段、缺哪些字段，不联网。不写表号时列出全部已保存的表。
all 是每条记录都有，3 of 5 是只有一部分有，none 是网站给了空的或根本没有。不推测缺失的内容。
"""
import sys
from collections import Counter

import storage
from catalog import saved_tables
from fetcher import get_area, is_blank, read_indicators

# 归档里查不出来的内容，程序不能代替人判断 / nothing in the files can answer these
NOT_CHECKED = ["headers of the request and the response", "the time when a request was sent",
               "layout and indentation of the table on the web page", "which indicator belongs under which",
               "areas other than the 31 provinces", "whether the web page shows the same values"]


def filled(value):
    """
    Is there any content? 0 and False are content.
    有没有内容。0 和 False 也算有内容。
    """
    return not is_blank(value) and value != [] and value != {}


def count_fields(table):
    """
    Look at the newest finished version. Return {field: (how many records have it, how many records there are)}.
    检查最新的完成版本，返回 {字段: (有内容的记录数, 记录总数)}。
    """
    folder = storage.list_versions(table)[0]
    last = storage.read_file(folder / storage.LAST_FILE)
    records, batches = storage.read_batches(folder, len(last["files"]))
    have, total = Counter(), Counter()

    def look(kind, item, names):
        for name in names:
            total[f"{kind} {name}"] += 1
            have[f"{kind} {name}"] += filled(item.get(name))
    look("table", last["table"], ("code", "id", "path", "root_id", "explain"))
    look("version", last, ("database", "version", "started_at", "fetched_at"))
    for record, file in zip(records, last["files"]):
        look("response", {**record, "sha256": file["sha256"]},
             ("number", "kind", "method", "url", "request", "status", "fetched_at", "response", "sha256"))
    for indicator in read_indicators(batches[0]):
        look("indicator", indicator, ("_id", "i_showname", "_name", "kj1_name", "kj2_name", "kj3_name", "dp_name", "ek", "ds_order", "du", "du_name",
                                      "num_accuracy_value", "i_mark", "i_annotation", "daterange_sdate", "daterange_edate"))
    for batch in batches[1:]:
        for period in batch:
            look("period", period, ("code", "name"))
            for v in period["values"]:
                look("cell", {"area code": get_area(v), "area name": v.get("da_name") or v.get("area"), "value": v["value"]},
                     ("area code", "area name", "value"))
    return {name: (have[name], total[name]) for name in total}


def main(keys):
    """
    Print one table for people. Return 2 if a table is not known or not saved.
    给人看的清单。表不认识或没有保存过时返回 2。
    """
    tables = {f"{t['code']}:{t['id']}": t for t in saved_tables()}
    wanted = keys or [key for key, t in tables.items() if storage.list_versions(t)]
    wrong = [key for key in wanted if key not in tables or not storage.list_versions(tables[key])
             or not (storage.list_versions(tables[key])[0] / storage.LAST_FILE).exists()]
    if wrong or not wanted:
        print("Not saved in the new format, or version.json.gz is missing:", ", ".join(wrong) or "no table at all")
        return 2
    for key in wanted:
        print(key, tables[key]["path"])
        for name, (have, total) in count_fields(tables[key]).items():
            print(f"    {name:30} {'all' if have == total else 'none' if not have else f'{have} of {total}'}")
    print("Cannot be checked with the saved files:", "; ".join(NOT_CHECKED))
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
